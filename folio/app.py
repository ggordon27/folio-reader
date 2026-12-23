"""FastAPI application for Folio — Google Drive EPUB Reader & Gemini Study Companion."""

from __future__ import annotations

import asyncio
import hmac
import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import traceback
import urllib.parse
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from .auth import get_active_passcode, is_request_authenticated, make_session_token
from .config import BOOKS_DIR, DATA_DIR, GDRIVE_BIN, HIGHLIGHT_SCHEMA, STATIC_DIR, validate_book_id
from .db import (
    delete_annotation_fts,
    get_db,
    get_progress_summary_for_book,
    get_setting,
    init_db,
    parse_concept_tags,
    parse_pdf_page_number,
    resolve_gemini_api_key,
    set_setting,
    upsert_annotation_fts,
)
from .drive import (
    compile_uncompiled_folder_to_drive,
    ensure_book_downloaded_and_parsed,
    export_notes_to_gdoc,
    find_cached_cover,
    get_all_books,
    get_drive_oauth_config,
    get_epub_cache_stats,
    has_drive_oauth,
    hide_book,
    list_hidden_books,
    list_uncompiled_folders,
    prune_stale_epub_cache,
    restore_hidden_book,
    save_cover_thumbnail,
    schedule_book_auto_sync,
    set_drive_token_cache,
    start_background_metadata_enrichment,
    start_periodic_drive_sync,
    sync_annotations_to_drive,
    sync_library_from_drive,
    sync_pdfs_from_drive,
)
from .epub import (
    get_chapter_plain_text,
    read_epub_resource,
    search_all_books_and_notes,
    search_book_passages_fts,
)
from .export import (
    build_project_export_zip,
    companion_filename_for,
    format_annotations_markdown,
    format_bibtex,
    format_chicago_citation,
    format_concept_ledger_markdown,
    format_csl_json,
)
from .gemini import call_gemini_interactions_api, stream_gemini_interactions_api
from .pdf_reader import lookup_crossref_doi
from .zotero import (
    get_zotero_status,
    get_zotero_sync_progress,
    link_book_to_zotero,
    resolve_or_import_zotero_item,
    search_zotero_items,
    start_zotero_sync_background,
    sync_notes_to_zotero,
    sync_zotero_library,
    verify_zotero_api_key,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    start_periodic_drive_sync()
    if has_drive_oauth():
        start_background_metadata_enrichment(limit=300)
    print(f"Folio data directory: {DATA_DIR}", flush=True)
    yield


class SelectiveGZipMiddleware:
    """
    Wraps Starlette's GZipMiddleware but bypasses paths that must never be buffered or recompressed:
    - /pdf/* (already compressed PDFs; gzip breaks HTTP 206 byte-range progressive loading in PDF.js)
    - /api/books/*/gemini/stream and /api/gemini/compare/stream (SSE streams must flush chunks immediately without gzip buffering)
    - /api/books/*/cover (already compressed JPEG/PNG/WebP thumbnails)
    """

    def __init__(self, app_inner, minimum_size: int = 512):
        self.app_inner = app_inner
        self.gzip = GZipMiddleware(app_inner, minimum_size=minimum_size)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = scope.get("path") or ""
            if (
                path.startswith("/pdf/")
                or path.endswith("/gemini/stream")
                or path == "/api/gemini/compare/stream"
                or path.endswith("/cover")
            ):
                await self.app_inner(scope, receive, send)
                return
        await self.gzip(scope, receive, send)


app = FastAPI(title="Folio EPUB Reader", docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(SelectiveGZipMiddleware, minimum_size=512)

_PUBLIC_PATHS = {
    "/api/auth/status",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/drive/oauth/callback",
}

_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAILURES: Dict[str, List[float]] = {}
_LOGIN_WINDOW_SECS = 900.0
_LOGIN_MAX_FAILS = 10


def _client_ip(request: Request) -> str:
    fwd_header = request.headers.get("x-forwarded-for") or ""
    if fwd_header:
        parts = [p.strip() for p in fwd_header.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def _is_https_request(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").lower()
    return proto == "https"


def _check_login_rate_limit(ip: str) -> bool:
    now = time.time()
    with _LOGIN_FAIL_LOCK:
        stamps = [t for t in _LOGIN_FAILURES.get(ip, []) if now - t < _LOGIN_WINDOW_SECS]
        if stamps:
            _LOGIN_FAILURES[ip] = stamps
        else:
            _LOGIN_FAILURES.pop(ip, None)
        return len(stamps) >= _LOGIN_MAX_FAILS


def _record_login_failure(ip: str):
    now = time.time()
    with _LOGIN_FAIL_LOCK:
        if len(_LOGIN_FAILURES) > 1000:
            stale = [k for k, v in _LOGIN_FAILURES.items() if not v or now - v[-1] >= _LOGIN_WINDOW_SECS]
            for k in stale:
                _LOGIN_FAILURES.pop(k, None)
            if len(_LOGIN_FAILURES) > 1000:
                _LOGIN_FAILURES.clear()
        stamps = [t for t in _LOGIN_FAILURES.get(ip, []) if now - t < _LOGIN_WINDOW_SECS]
        stamps.append(now)
        _LOGIN_FAILURES[ip] = stamps


def _clear_login_failures(ip: str):
    with _LOGIN_FAIL_LOCK:
        _LOGIN_FAILURES.pop(ip, None)


def _content_disposition_attachment(fname: str) -> str:
    clean = re.sub(r'[\r\n"]+', "_", str(fname or "export")).strip() or "export"
    ascii_fallback = clean.encode("ascii", "ignore").decode("ascii").strip() or "export"
    utf8_encoded = urllib.parse.quote(clean, safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{utf8_encoded}"


def _require_valid_book_id(book_id: str) -> str:
    try:
        return validate_book_id(book_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.middleware("http")
async def auth_and_error_middleware(request: Request, call_next):
    path = request.url.path
    try:
        if (path.startswith("/api/") or path.startswith("/epub/") or path.startswith("/pdf/")) and path not in _PUBLIC_PATHS:
            if not is_request_authenticated(request):
                return JSONResponse(
                    {"error": "Authentication required", "code": "AUTH_REQUIRED"},
                    status_code=401,
                    headers={"Cache-Control": "no-store"},
                )
        return await call_next(request)
    except HTTPException as exc:
        return JSONResponse(
            {"error": str(exc.detail), "code": "ERROR"},
            status_code=exc.status_code,
            headers={"Cache-Control": "no-store"},
        )
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(
            {"error": str(exc), "code": "ERROR"},
            status_code=500,
            headers={"Cache-Control": "no-store"},
        )


def _base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "127.0.0.1:8765"
    return f"{proto}://{host}"


async def _read_json_body(request: Request) -> Dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON request body") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="JSON request body must be an object")
    return parsed


# --- Auth Endpoints ---


@app.get("/api/auth/status")
def api_auth_status(request: Request):
    return JSONResponse(
        {
            "passcode_required": bool(get_active_passcode()),
            "authenticated": is_request_authenticated(request),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/auth/login")
def api_auth_login(request: Request, body: Optional[Dict[str, Any]] = Body(default=None)):
    ip = _client_ip(request)
    if _check_login_rate_limit(ip):
        return JSONResponse(
            {"error": "Too many failed attempts. Try again in 15 minutes.", "code": "RATE_LIMITED"},
            status_code=429,
            headers={"Cache-Control": "no-store"},
        )
    data = body or {}
    entered = str(data.get("passcode") or "").strip()
    expected = get_active_passcode()
    if expected and not hmac.compare_digest(entered, expected):
        _record_login_failure(ip)
        return JSONResponse({"error": "Incorrect passcode", "code": "INVALID_PASSCODE"}, status_code=401)
    _clear_login_failures(ip)
    resp = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    if expected:
        tok = make_session_token(expected)
        resp.set_cookie(
            key="folio_session",
            value=tok,
            path="/",
            max_age=30 * 86400,
            httponly=True,
            secure=_is_https_request(request),
            samesite="lax",
        )
    return resp


@app.post("/api/auth/logout")
def api_auth_logout(request: Request):
    resp = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    resp.set_cookie(
        key="folio_session",
        value="",
        path="/",
        max_age=0,
        httponly=True,
        secure=_is_https_request(request),
        samesite="lax",
    )
    return resp


# --- Google Drive OAuth ---


@app.get("/api/drive/oauth/start")
def api_drive_oauth_start(request: Request):
    cfg = get_drive_oauth_config()
    if not (cfg["client_id"] and cfg["client_secret"]):
        return JSONResponse({"error": "Set Google Client ID and Client Secret in Settings first.", "code": "ERROR"}, status_code=400)
    redirect_uri = f"{_base_url(request)}/api/drive/oauth/callback"
    state_nonce = secrets.token_urlsafe(24)
    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "https://www.googleapis.com/auth/drive",
        "access_type": "offline",
        "prompt": "consent",
        "state": state_nonce,
    }
    auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)
    resp = JSONResponse({"auth_url": auth_url}, headers={"Cache-Control": "no-store"})
    resp.set_cookie(
        key="folio_oauth_state",
        value=state_nonce,
        path="/",
        max_age=600,
        httponly=True,
        secure=_is_https_request(request),
        samesite="lax",
    )
    return resp


@app.get("/api/drive/oauth/callback")
def api_drive_oauth_callback(request: Request, code: str = "", state: str = ""):
    code = code.strip()
    state = state.strip()
    expected_state = (request.cookies.get("folio_oauth_state") or "").strip()
    if not code:
        return JSONResponse({"error": "Missing OAuth code"}, status_code=400)
    if not state or not expected_state or not hmac.compare_digest(state, expected_state):
        return JSONResponse({"error": "Invalid or expired OAuth state. Please start Google Drive connection again."}, status_code=400)
    cfg = get_drive_oauth_config()
    redirect_uri = f"{_base_url(request)}/api/drive/oauth/callback"
    with httpx.Client(timeout=30.0) as client:
        resp = client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if resp.status_code != 200:
            return JSONResponse({"error": f"OAuth exchange failed: {resp.text}"}, status_code=400)
        tok_data = resp.json()
    if tok_data.get("refresh_token"):
        set_setting("google_refresh_token", tok_data["refresh_token"])
    set_drive_token_cache(tok_data.get("access_token", ""), float(tok_data.get("expires_in", 3500)))
    redirect = RedirectResponse(url="/?drive_connected=1", status_code=302)
    redirect.set_cookie(
        key="folio_oauth_state",
        value="",
        path="/",
        max_age=0,
        httponly=True,
        secure=_is_https_request(request),
        samesite="lax",
    )
    return redirect


# --- Status, Settings & Cache ---


@app.get("/api/status")
def api_status():
    api_key = resolve_gemini_api_key()
    model = get_setting("gemini_model", "gemini-4-helium")
    oauth_cfg = get_drive_oauth_config()
    return {
        "ok": True,
        "gdrive_connected": has_drive_oauth() or os.path.exists(GDRIVE_BIN),
        "drive_oauth_connected": has_drive_oauth(),
        "google_client_id": oauth_cfg["client_id"],
        "passcode_enabled": bool(get_active_passcode()),
        "gemini_configured": bool(api_key),
        "gemini_key_masked": (api_key[:4] + "..." + api_key[-4:]) if len(api_key) > 8 else ("Configured" if api_key else ""),
        "gemini_model": model,
        "zotero": get_zotero_status(),
    }


@app.post("/api/settings")
def api_settings(request: Request, body: Optional[Dict[str, Any]] = Body(default=None)):
    data = body or {}
    if "gemini_api_key" in data:
        set_setting("gemini_api_key", str(data["gemini_api_key"]).strip())
    if "gemini_model" in data and str(data["gemini_model"]).strip():
        set_setting("gemini_model", str(data["gemini_model"]).strip())
    if "google_client_id" in data:
        set_setting("google_client_id", str(data["google_client_id"]).strip())
    if "google_client_secret" in data and str(data["google_client_secret"]).strip():
        set_setting("google_client_secret", str(data["google_client_secret"]).strip())
    if "zotero_user_id" in data:
        set_setting("zotero_user_id", str(data["zotero_user_id"]).strip())
    if "zotero_api_key" in data:
        z_key = str(data["zotero_api_key"]).strip()
        set_setting("zotero_api_key", z_key)
        if z_key and not str(data.get("zotero_user_id") or "").strip():
            try:
                verify_zotero_api_key(z_key, save_user_id=True)
            except Exception:
                pass
    if "zotero_auto_sync" in data:
        set_setting("zotero_auto_sync", "1" if data["zotero_auto_sync"] else "0")

    new_cookie = None
    if "folio_passcode" in data and not os.environ.get("FOLIO_PASSCODE", "").strip():
        new_pc = str(data["folio_passcode"]).strip()
        set_setting("folio_passcode", new_pc)
        if new_pc:
            new_cookie = make_session_token(new_pc)

    api_key = resolve_gemini_api_key()
    resp = JSONResponse(
        {
            "ok": True,
            "gemini_configured": bool(api_key),
            "gemini_key_masked": (api_key[:4] + "..." + api_key[-4:]) if len(api_key) > 8 else ("Configured" if api_key else ""),
            "gemini_model": get_setting("gemini_model", "gemini-4-helium"),
            "drive_oauth_connected": has_drive_oauth(),
            "passcode_enabled": bool(get_active_passcode()),
            "zotero": get_zotero_status(),
        },
        headers={"Cache-Control": "no-store"},
    )
    if new_cookie:
        resp.set_cookie(
            key="folio_session",
            value=new_cookie,
            path="/",
            max_age=30 * 86400,
            httponly=True,
            secure=_is_https_request(request),
            samesite="lax",
        )
    return resp


@app.get("/api/cache/stats")
def api_cache_stats(days: int = Query(10)):
    return get_epub_cache_stats(days=days)


@app.post("/api/cache/prune")
def api_cache_prune(body: Optional[Dict[str, Any]] = Body(default=None)):
    data = body or {}
    days = int(data.get("days", 10))
    return prune_stale_epub_cache(days=days)


# --- Books & Search ---


@app.get("/api/books")
def api_books():
    books = get_all_books()
    if not books:
        books = sync_library_from_drive()
    uncompiled = list_uncompiled_folders()
    return JSONResponse(
        {"books": books, "uncompiled_folders": uncompiled},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/books/sync")
def api_books_sync(scope: str = Query("epub")):
    try:
        if scope == "pdf":
            return sync_pdfs_from_drive()
        books = sync_library_from_drive(allow_cache_fallback=False)
        if scope == "all":
            pdf_res = sync_pdfs_from_drive()
            all_books = get_all_books()
            return {
                **pdf_res,
                "books": all_books,
                "epub_count": len(books),
                "uncompiled_folders": list_uncompiled_folders(),
            }
        return {"books": books, "uncompiled_folders": list_uncompiled_folders()}
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.get("/api/pdfs/uncompiled")
def api_uncompiled_pdfs():
    return JSONResponse({"uncompiled_folders": list_uncompiled_folders()}, headers={"Cache-Control": "no-store"})


@app.post("/api/pdfs/sync")
def api_pdfs_sync():
    try:
        return sync_pdfs_from_drive()
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.post("/api/pdfs/compile/{folder_id}")
def api_compile_uncompiled_folder(folder_id: str):
    folder_id = _require_valid_book_id(folder_id)
    try:
        return compile_uncompiled_folder_to_drive(folder_id)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.get("/api/search")
def api_global_search(
    q: str = Query(""),
    color: str = Query(""),
    tag: str = Query(""),
    concept: str = Query(""),
    author: str = Query(""),
    fmt: str = Query(""),
    project_id: str = Query(""),
):
    return search_all_books_and_notes(
        q.strip(),
        color=color,
        tag=tag,
        concept=concept,
        author=author,
        fmt=fmt,
        project_id=project_id,
    )


@app.get("/api/books/hidden")
def api_hidden_books():
    return JSONResponse({"hidden_books": list_hidden_books()}, headers={"Cache-Control": "no-store"})


@app.delete("/api/books/{book_id}")
def api_hide_book(book_id: str):
    book_id = _require_valid_book_id(book_id)
    return hide_book(book_id)


@app.post("/api/books/{book_id}/restore")
def api_restore_book(book_id: str):
    book_id = _require_valid_book_id(book_id)
    return restore_hidden_book(book_id)


@app.get("/api/books/{book_id}")
def api_get_book(book_id: str):
    book_id = _require_valid_book_id(book_id)
    book = ensure_book_downloaded_and_parsed(book_id)
    conn = get_db()
    try:
        anns = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM annotations WHERE book_id = ? AND COALESCE(deleted_at, '') = '' ORDER BY chapter_index ASC, created_at ASC",
                (book_id,),
            ).fetchall()
        ]
        chats = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM chats WHERE book_id = ? ORDER BY created_at ASC",
                (book_id,),
            ).fetchall()
        ]
        bookmarks = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM bookmarks WHERE book_id = ? ORDER BY chapter_index ASC, scroll_percent ASC, created_at ASC",
                (book_id,),
            ).fetchall()
        ]
    finally:
        conn.close()

    raw_tags = book.get("tags") or "[]"
    try:
        book["tags"] = json.loads(raw_tags) if isinstance(raw_tags, str) else list(raw_tags)
    except Exception:
        book["tags"] = []
    raw_ztags = book.get("zotero_tags") or "[]"
    try:
        book["zotero_tags"] = json.loads(raw_ztags) if isinstance(raw_ztags, str) else list(raw_ztags)
    except Exception:
        book["zotero_tags"] = []
    book["annotations"] = anns
    book["chats"] = chats
    book["bookmarks"] = bookmarks
    book["reading_report"] = get_setting(f"report_{book_id}", "")
    return JSONResponse(book, headers={"Cache-Control": "no-store"})


@app.get("/api/books/{book_id}/cover")
def api_book_cover(book_id: str):
    book_id = _require_valid_book_id(book_id)
    cached_path = find_cached_cover(book_id)
    if cached_path:
        ctype, _ = mimetypes.guess_type(str(cached_path))
        return FileResponse(
            path=str(cached_path),
            media_type=ctype or "image/jpeg",
            headers={"Cache-Control": "private, max-age=604800"},
        )
    conn = get_db()
    try:
        row = conn.execute("SELECT cover_href, downloaded, COALESCE(format, 'epub') AS format FROM books WHERE id = ?", (book_id,)).fetchone()
    finally:
        conn.close()
    if row and row["downloaded"]:
        if row["format"] == "pdf":
            pdf_path = BOOKS_DIR / book_id / "book.pdf"
            if pdf_path.is_file():
                from .pdf_reader import render_pdf_cover

                raw = render_pdf_cover(pdf_path)
                if raw:
                    save_cover_thumbnail(book_id, raw, "cover.jpg")
                    return Response(
                        content=raw,
                        media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=604800"},
                    )
        elif row["cover_href"]:
            res = read_epub_resource(book_id, row["cover_href"])
            if res:
                raw, ctype = res
                save_cover_thumbnail(book_id, raw, row["cover_href"])
                return Response(
                    content=raw,
                    media_type=ctype,
                    headers={"Cache-Control": "private, max-age=604800"},
                )
    return Response(content="Cover not found", status_code=404)


@app.get("/api/books/{book_id}/search")
def api_book_search(book_id: str, q: str = Query("")):
    book_id = _require_valid_book_id(book_id)
    q = q.strip()
    if not q:
        return {"results": []}
    ensure_book_downloaded_and_parsed(book_id)
    results = search_book_passages_fts(book_id, q, max_results=20)
    return {"results": results}


@app.post("/api/books/{book_id}/progress")
def api_book_progress(book_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    book_id = _require_valid_book_id(book_id)
    data = body or {}
    ch_idx = int(data.get("chapter_index", 0))
    scroll_pct = float(data.get("scroll_percent", 0.0))
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    try:
        ch_cnt, tot_words, ch_title, pct = get_progress_summary_for_book(conn, book_id, ch_idx, scroll_pct)
        with conn:
            conn.execute(
                """
                UPDATE books
                SET last_chapter_index = ?, scroll_percent = ?, last_opened_at = ?,
                    chapter_count = COALESCE(NULLIF(?, 0), chapter_count),
                    total_words = COALESCE(NULLIF(?, 0), total_words),
                    last_chapter_title = ?, progress_percent = ?
                WHERE id = ?
                """,
                (ch_idx, scroll_pct, now_iso, ch_cnt, tot_words, ch_title, pct, book_id),
            )
    finally:
        conn.close()
    return {"ok": True}


@app.post("/api/books/{book_id}/tags")
def api_book_tags(book_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    book_id = _require_valid_book_id(book_id)
    data = body or {}
    raw_tags = data.get("tags") or []
    clean_tags = []
    seen_tags = set()
    for t in raw_tags:
        ts = str(t).strip()
        if ts and ts.lower() not in seen_tags:
            seen_tags.add(ts.lower())
            clean_tags.append(ts)
    conn = get_db()
    try:
        with conn:
            conn.execute("UPDATE books SET tags = ? WHERE id = ?", (json.dumps(clean_tags), book_id))
    finally:
        conn.close()
    return {"ok": True, "tags": clean_tags}


# --- Bookmarks ---


@app.post("/api/books/{book_id}/bookmarks")
def api_add_bookmark(book_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    book_id = _require_valid_book_id(book_id)
    data = body or {}
    bm_id = data.get("id") or f"bm_{secrets.token_hex(8)}"
    ch_idx = int(data.get("chapter_index", 0))
    ch_title = (data.get("chapter_title") or "").strip()
    scroll_pct = float(data.get("scroll_percent", 0.0))
    label = (data.get("label") or "").strip() or f"Section {ch_idx + 1} ({round(scroll_pct * 100)}%)"
    excerpt = (data.get("excerpt") or "").strip()[:240]
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO bookmarks (id, book_id, chapter_index, chapter_title, scroll_percent, label, excerpt, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    label = excluded.label,
                    scroll_percent = excluded.scroll_percent
                WHERE bookmarks.book_id = excluded.book_id
                """,
                (bm_id, book_id, ch_idx, ch_title, scroll_pct, label, excerpt, now_iso),
            )
        bm_row = conn.execute("SELECT * FROM bookmarks WHERE id = ? AND book_id = ?", (bm_id, book_id)).fetchone()
    finally:
        conn.close()
    if not bm_row:
        raise HTTPException(status_code=409, detail="Bookmark ID belongs to another book")
    return {"bookmark": dict(bm_row)}


@app.delete("/api/books/{book_id}/bookmarks/{bm_id}")
def api_delete_bookmark(book_id: str, bm_id: str):
    book_id = _require_valid_book_id(book_id)
    conn = get_db()
    try:
        with conn:
            conn.execute("DELETE FROM bookmarks WHERE id = ? AND book_id = ?", (bm_id, book_id))
    finally:
        conn.close()
    return {"ok": True}


# --- Annotations & Drive Sync ---


@app.post("/api/books/{book_id}/annotations")
def api_upsert_annotation(book_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    book_id = _require_valid_book_id(book_id)
    data = body or {}
    ann_id = data.get("id") or f"ann_{secrets.token_hex(8)}"
    now_iso = datetime.now(timezone.utc).isoformat()
    page_number = str(data.get("page_number") or "")
    pdf_page = int(data.get("pdf_page") or 0)
    if pdf_page <= 0 and page_number:
        pdf_page = parse_pdf_page_number(page_number)
    has_tags_field = "tags" in data
    clean_tags = parse_concept_tags(data.get("tags")) if has_tags_field else None
    tags_json = json.dumps(clean_tags, ensure_ascii=False) if clean_tags is not None else "[]"
    conn = get_db()
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO annotations
                (id, book_id, chapter_index, chapter_href, chapter_title, page_number, pdf_page, selected_text, note, gemini_response, color, occurrence_index, tags, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    page_number = COALESCE(NULLIF(excluded.page_number, ''), annotations.page_number),
                    pdf_page = CASE WHEN excluded.pdf_page > 0 THEN excluded.pdf_page ELSE annotations.pdf_page END,
                    note = excluded.note,
                    gemini_response = excluded.gemini_response,
                    color = excluded.color,
                    tags = CASE WHEN ? THEN excluded.tags ELSE COALESCE(annotations.tags, '[]') END,
                    deleted_at = '',
                    updated_at = excluded.updated_at
                WHERE annotations.book_id = excluded.book_id
                """,
                (
                    ann_id,
                    book_id,
                    int(data.get("chapter_index", 0)),
                    data.get("chapter_href", ""),
                    data.get("chapter_title", ""),
                    page_number,
                    pdf_page,
                    data.get("selected_text", ""),
                    data.get("note", ""),
                    data.get("gemini_response", ""),
                    data.get("color", "yellow"),
                    int(data.get("occurrence_index", 0)),
                    tags_json,
                    now_iso,
                    now_iso,
                    1 if has_tags_field else 0,
                ),
            )
            row = conn.execute("SELECT * FROM annotations WHERE id = ? AND book_id = ?", (ann_id, book_id)).fetchone()
            if not row:
                raise HTTPException(status_code=409, detail="Annotation ID belongs to another book")
            ann_dict = dict(row)
            upsert_annotation_fts(ann_dict, conn=conn)
            conn.execute("UPDATE books SET annotations_dirty_at = ? WHERE id = ?", (now_iso, book_id))
    finally:
        conn.close()
    schedule_book_auto_sync(book_id)
    return {"annotation": ann_dict}


@app.delete("/api/books/{book_id}/annotations/{ann_id}")
def api_delete_annotation(book_id: str, ann_id: str):
    book_id = _require_valid_book_id(book_id)
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    try:
        with conn:
            conn.execute(
                "UPDATE annotations SET deleted_at = ?, updated_at = ? WHERE id = ? AND book_id = ?",
                (now_iso, now_iso, ann_id, book_id),
            )
            delete_annotation_fts(ann_id, conn=conn)
            conn.execute("UPDATE books SET annotations_dirty_at = ? WHERE id = ?", (now_iso, book_id))
    finally:
        conn.close()
    schedule_book_auto_sync(book_id)
    return {"ok": True}


@app.post("/api/books/{book_id}/sync-drive")
def api_sync_drive(book_id: str):
    book_id = _require_valid_book_id(book_id)
    return sync_annotations_to_drive(book_id)


# --- Zotero Integration ---


@app.get("/api/zotero/status")
def api_zotero_status():
    return JSONResponse(get_zotero_status(), headers={"Cache-Control": "no-store"})


@app.post("/api/zotero/test")
def api_zotero_test(body: Optional[Dict[str, Any]] = Body(default=None)):
    data = body or {}
    key = str(data.get("api_key") or "").strip() or get_setting("zotero_api_key", "").strip() or os.environ.get("ZOTERO_API_KEY", "").strip()
    try:
        res = verify_zotero_api_key(key, save_user_id=True)
        if data.get("api_key") and str(data["api_key"]).strip():
            set_setting("zotero_api_key", str(data["api_key"]).strip())
        return JSONResponse(res, headers={"Cache-Control": "no-store"})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.post("/api/zotero/sync")
def api_zotero_sync(full: bool = Query(False), background: bool = Query(False)):
    try:
        if background:
            return JSONResponse(start_zotero_sync_background(full_sync=full), headers={"Cache-Control": "no-store"})
        return JSONResponse(sync_zotero_library(full_sync=full), headers={"Cache-Control": "no-store"})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.get("/api/zotero/sync/status")
def api_zotero_sync_status():
    return JSONResponse(get_zotero_sync_progress(), headers={"Cache-Control": "no-store"})


@app.get("/api/zotero/search")
def api_zotero_search(q: str = Query(""), limit: int = Query(20)):
    try:
        return JSONResponse({"items": search_zotero_items(q, limit=limit)}, headers={"Cache-Control": "no-store"})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.post("/api/zotero/open/{zotero_key}")
def api_zotero_open(zotero_key: str):
    try:
        return JSONResponse(resolve_or_import_zotero_item(zotero_key), headers={"Cache-Control": "no-store"})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.post("/api/books/{book_id}/sync-zotero")
def api_sync_book_zotero(book_id: str, request: Request):
    book_id = _require_valid_book_id(book_id)
    try:
        return JSONResponse(
            sync_notes_to_zotero(book_id, folio_base_url=_base_url(request)),
            headers={"Cache-Control": "no-store"},
        )
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.post("/api/books/{book_id}/link-zotero")
def api_link_book_zotero(book_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    book_id = _require_valid_book_id(book_id)
    data = body or {}
    zkey = str(data.get("zotero_key") or "").strip()
    try:
        return JSONResponse(link_book_to_zotero(book_id, zkey), headers={"Cache-Control": "no-store"})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


# --- Exports ---


@app.get("/api/books/{book_id}/export.md")
def api_export_md(book_id: str):
    book_id = _require_valid_book_id(book_id)
    conn = get_db()
    try:
        book_row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        ann_rows = conn.execute(
            "SELECT * FROM annotations WHERE book_id = ? AND COALESCE(deleted_at, '') = '' ORDER BY chapter_index ASC, created_at ASC",
            (book_id,),
        ).fetchall()
    finally:
        conn.close()
    if not book_row:
        return JSONResponse({"error": "Book not found", "code": "ERROR"}, status_code=404)
    md_text = format_annotations_markdown(dict(book_row), [dict(r) for r in ann_rows])
    fname = companion_filename_for(book_row["name"], "-notes.md")
    return Response(
        content=md_text.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": _content_disposition_attachment(fname)},
    )


@app.get("/api/books/{book_id}/export.bib")
def api_export_bib(book_id: str):
    book_id = _require_valid_book_id(book_id)
    conn = get_db()
    try:
        book_row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    finally:
        conn.close()
    if not book_row:
        return JSONResponse({"error": "Book not found", "code": "ERROR"}, status_code=404)
    bib_text = format_bibtex(dict(book_row))
    fname = companion_filename_for(book_row["name"], ".bib")
    return Response(
        content=bib_text.encode("utf-8"),
        media_type="application/x-bibtex; charset=utf-8",
        headers={"Content-Disposition": _content_disposition_attachment(fname)},
    )


@app.get("/api/books/{book_id}/export.csl.json")
def api_export_csl_json(book_id: str):
    book_id = _require_valid_book_id(book_id)
    conn = get_db()
    try:
        book_row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    finally:
        conn.close()
    if not book_row:
        return JSONResponse({"error": "Book not found", "code": "ERROR"}, status_code=404)
    csl_text = format_csl_json(dict(book_row))
    fname = companion_filename_for(book_row["name"], ".csl.json")
    return Response(
        content=csl_text.encode("utf-8"),
        media_type="application/vnd.citationstyles.csl+json; charset=utf-8",
        headers={"Content-Disposition": _content_disposition_attachment(fname)},
    )


_ALLOWED_META_STR_FIELDS = (
    "title",
    "author",
    "publisher",
    "pub_year",
    "entry_type",
    "container_title",
    "volume",
    "issue",
    "pages",
    "place",
    "edition",
    "doi",
    "isbn",
)


@app.patch("/api/books/{book_id}/metadata")
def api_update_book_metadata(book_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    book_id = _require_valid_book_id(book_id)
    data = body or {}
    updates: Dict[str, Any] = {}
    for field in _ALLOWED_META_STR_FIELDS:
        if field in data and data[field] is not None:
            val = str(data[field]).strip()
            if field == "entry_type" and val not in ("", "book", "article", "incollection"):
                raise HTTPException(status_code=400, detail="Invalid entry_type")
            updates[field] = val
    if "page_offset" in data and data["page_offset"] is not None:
        try:
            updates["page_offset"] = int(data["page_offset"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="page_offset must be an integer") from exc

    if not updates:
        raise HTTPException(status_code=400, detail="No metadata fields provided")

    set_clauses = ", ".join(f"{k} = ?" for k in updates.keys())
    params = list(updates.values()) + [book_id]
    conn = get_db()
    try:
        with conn:
            conn.execute(f"UPDATE books SET {set_clauses}, meta_verified = 1 WHERE id = ?", params)
        row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return JSONResponse({"error": "Book not found", "code": "ERROR"}, status_code=404)
    book_dict = dict(row)
    book_dict.pop("manifest_json", None)
    return {"ok": True, "book": book_dict}


@app.post("/api/books/{book_id}/lookup-doi")
def api_lookup_book_doi(book_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    book_id = _require_valid_book_id(book_id)
    data = body or {}
    doi = str(data.get("doi") or "").strip()
    if not doi:
        raise HTTPException(status_code=400, detail="Provide a DOI")
    meta = lookup_crossref_doi(doi)
    if not meta:
        return JSONResponse({"error": "No CrossRef record found for that DOI", "code": "NOT_FOUND"}, status_code=404)
    return {"ok": True, "metadata": meta}


@app.post("/api/books/{book_id}/export-gdoc")
def api_export_gdoc(book_id: str):
    book_id = _require_valid_book_id(book_id)
    res = export_notes_to_gdoc(book_id)
    return {"ok": True, "doc": res}


# --- Phase 4: Cross-Library Concept Ledger ---


@app.get("/api/concepts")
def api_list_concepts(project_id: str = Query("")):
    proj = project_id.strip()
    conn = get_db()
    try:
        if proj:
            rows = conn.execute(
                """
                SELECT a.book_id, a.color, a.tags
                FROM annotations a
                JOIN project_books pb ON pb.book_id = a.book_id
                WHERE pb.project_id = ? AND COALESCE(a.deleted_at, '') = '' AND COALESCE(a.tags, '[]') != '[]' AND COALESCE(a.tags, '') != ''
                """,
                (proj,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT book_id, color, tags FROM annotations WHERE COALESCE(deleted_at, '') = '' AND COALESCE(tags, '[]') != '[]' AND COALESCE(tags, '') != ''"
            ).fetchall()
    finally:
        conn.close()

    agg: Dict[str, dict] = {}
    for r in rows:
        c = (r["color"] or "yellow").lower()
        for t in parse_concept_tags(r["tags"]):
            entry = agg.setdefault(t, {"tag": t, "count": 0, "books": set(), "colors": {}})
            entry["count"] += 1
            entry["books"].add(r["book_id"])
            entry["colors"][c] = entry["colors"].get(c, 0) + 1

    concepts = [
        {
            "tag": v["tag"],
            "count": v["count"],
            "book_count": len(v["books"]),
            "colors": v["colors"],
        }
        for v in agg.values()
    ]
    concepts.sort(key=lambda x: (-x["count"], x["tag"]))
    return {"concepts": concepts}


def _query_concept_entries(tag: str, color: str = "", project_id: str = "") -> List[dict]:
    clean_tag = re.sub(r"[^a-z0-9_\-]", "", tag.strip().lstrip("#").lower())
    if not clean_tag:
        return []
    color_f = (color or "").strip().lower()
    proj_f = (project_id or "").strip()

    where = ["COALESCE(a.deleted_at, '') = ''", "LOWER(COALESCE(a.tags, '[]')) LIKE ?"]
    params: list = [f'%"{clean_tag}"%']
    if color_f:
        where.append("LOWER(COALESCE(a.color, 'yellow')) = ?")
        params.append(color_f)
    if proj_f:
        where.append("EXISTS (SELECT 1 FROM project_books pb WHERE pb.project_id = ? AND pb.book_id = a.book_id)")
        params.append(proj_f)

    conn = get_db()
    try:
        rows = conn.execute(
            f"""
            SELECT a.*,
                   b.name AS book_name, b.title AS book_title, b.author AS book_author,
                   b.publisher AS book_publisher, b.pub_year AS book_pub_year,
                   b.entry_type AS book_entry_type, b.container_title AS book_container_title,
                   b.volume AS book_volume, b.issue AS book_issue, b.pages AS book_pages,
                   b.place AS book_place, b.doi AS book_doi, b.pdf_category AS book_pdf_category
            FROM annotations a
            JOIN books b ON b.id = a.book_id
            WHERE {' AND '.join(where)}
            ORDER BY b.author ASC, b.title ASC, a.chapter_index ASC, a.created_at ASC
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    entries = []
    for r in rows:
        d = dict(r)
        tags_list = parse_concept_tags(d.get("tags"))
        if clean_tag not in tags_list:
            continue
        book_proxy = {
            "name": d.get("book_name"),
            "title": d.get("book_title"),
            "author": d.get("book_author"),
            "publisher": d.get("book_publisher"),
            "pub_year": d.get("book_pub_year"),
            "entry_type": d.get("book_entry_type"),
            "container_title": d.get("book_container_title"),
            "volume": d.get("book_volume"),
            "issue": d.get("book_issue"),
            "pages": d.get("book_pages"),
            "place": d.get("book_place"),
            "doi": d.get("book_doi"),
            "pdf_category": d.get("book_pdf_category"),
        }
        d["tags_list"] = tags_list
        d["chicago_citation"] = format_chicago_citation(book_proxy, page=d.get("page_number") or "")
        entries.append(d)
    return entries


@app.get("/api/concepts/{tag}")
def api_get_concept(tag: str, color: str = Query(""), project_id: str = Query("")):
    clean_tag = re.sub(r"[^a-z0-9_\-]", "", tag.strip().lstrip("#").lower())
    entries = _query_concept_entries(clean_tag, color=color, project_id=project_id)
    return {"tag": clean_tag, "entries": entries, "count": len(entries)}


@app.get("/api/concepts/{tag}/export.md")
def api_export_concept_md(tag: str, color: str = Query(""), project_id: str = Query("")):
    clean_tag = re.sub(r"[^a-z0-9_\-]", "", tag.strip().lstrip("#").lower()) or "concept"
    entries = _query_concept_entries(clean_tag, color=color, project_id=project_id)
    md_text = format_concept_ledger_markdown(clean_tag, entries)
    return Response(
        content=md_text.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": _content_disposition_attachment(f"concept-{clean_tag}.md")},
    )


# --- Phase 4: Persistent Research Projects / Dossiers ---


@app.get("/api/projects")
def api_list_projects():
    conn = get_db()
    try:
        rows = conn.execute(
            """
            SELECT p.*,
                   (SELECT COUNT(*) FROM project_books pb WHERE pb.project_id = p.id) AS book_count,
                   (SELECT COUNT(*) FROM project_memos pm WHERE pm.project_id = p.id) AS memo_count
            FROM projects p
            ORDER BY p.updated_at DESC
            """
        ).fetchall()
    finally:
        conn.close()
    return {"projects": [dict(r) for r in rows]}


@app.post("/api/projects")
def api_create_project(body: Optional[Dict[str, Any]] = Body(default=None)):
    data = body or {}
    name = str(data.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Project name is required")
    desc = str(data.get("description") or "").strip()
    pid = f"proj_{secrets.token_hex(6)}"
    now_iso = datetime.now(timezone.utc).isoformat()
    book_ids = [_require_valid_book_id(b) for b in (data.get("book_ids") or []) if b]

    conn = get_db()
    try:
        with conn:
            conn.execute(
                "INSERT INTO projects (id, name, description, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (pid, name, desc, now_iso, now_iso),
            )
            for bid in book_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO project_books (project_id, book_id, role, notes, added_at) VALUES (?, ?, 'source', '', ?)",
                    (pid, bid, now_iso),
                )
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
    finally:
        conn.close()
    proj = dict(row)
    proj["book_count"] = len(book_ids)
    proj["memo_count"] = 0
    return {"ok": True, "project": proj}


@app.get("/api/projects/{project_id}")
def api_get_project(project_id: str):
    project_id = _require_valid_book_id(project_id)
    conn = get_db()
    try:
        prow = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not prow:
            return JSONResponse({"error": "Project not found", "code": "NOT_FOUND"}, status_code=404)
        brows = conn.execute(
            """
            SELECT b.id, b.name, b.title, b.author, b.publisher, b.pub_year, b.format, b.entry_type,
                   pb.role, pb.notes, pb.added_at,
                   (SELECT COUNT(*) FROM annotations a WHERE a.book_id = b.id AND COALESCE(a.deleted_at, '') = '') AS annotation_count
            FROM project_books pb
            JOIN books b ON b.id = pb.book_id
            WHERE pb.project_id = ?
            ORDER BY pb.added_at DESC
            """,
            (project_id,),
        ).fetchall()
        mrows = conn.execute(
            "SELECT * FROM project_memos WHERE project_id = ? ORDER BY updated_at DESC",
            (project_id,),
        ).fetchall()
    finally:
        conn.close()
    return {
        "project": dict(prow),
        "books": [dict(r) for r in brows],
        "memos": [dict(r) for r in mrows],
    }


@app.patch("/api/projects/{project_id}")
def api_update_project(project_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    project_id = _require_valid_book_id(project_id)
    data = body or {}
    now_iso = datetime.now(timezone.utc).isoformat()
    updates = {}
    if "name" in data and str(data["name"]).strip():
        updates["name"] = str(data["name"]).strip()
    if "description" in data:
        updates["description"] = str(data["description"] or "").strip()
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")
    set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
    conn = get_db()
    try:
        with conn:
            conn.execute(f"UPDATE projects SET {set_sql}, updated_at = ? WHERE id = ?", (*updates.values(), now_iso, project_id))
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return JSONResponse({"error": "Project not found", "code": "NOT_FOUND"}, status_code=404)
    return {"ok": True, "project": dict(row)}


@app.delete("/api/projects/{project_id}")
def api_delete_project(project_id: str):
    project_id = _require_valid_book_id(project_id)
    conn = get_db()
    try:
        with conn:
            conn.execute("DELETE FROM project_books WHERE project_id = ?", (project_id,))
            conn.execute("DELETE FROM project_memos WHERE project_id = ?", (project_id,))
            conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    finally:
        conn.close()
    return {"ok": True}


@app.post("/api/projects/{project_id}/books")
def api_add_project_book(project_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    project_id = _require_valid_book_id(project_id)
    data = body or {}
    book_id = _require_valid_book_id(str(data.get("book_id") or ""))
    role = str(data.get("role") or "source").strip()[:32]
    notes = str(data.get("notes") or "").strip()
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO project_books (project_id, book_id, role, notes, added_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(project_id, book_id) DO UPDATE SET role = excluded.role, notes = excluded.notes
                """,
                (project_id, book_id, role, notes, now_iso),
            )
            conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now_iso, project_id))
    finally:
        conn.close()
    return {"ok": True}


@app.delete("/api/projects/{project_id}/books/{book_id}")
def api_remove_project_book(project_id: str, book_id: str):
    project_id = _require_valid_book_id(project_id)
    book_id = _require_valid_book_id(book_id)
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    try:
        with conn:
            conn.execute("DELETE FROM project_books WHERE project_id = ? AND book_id = ?", (project_id, book_id))
            conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now_iso, project_id))
    finally:
        conn.close()
    return {"ok": True}


@app.post("/api/projects/{project_id}/memos")
def api_save_project_memo(project_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    project_id = _require_valid_book_id(project_id)
    data = body or {}
    title = str(data.get("title") or "").strip()
    content = str(data.get("content") or "").strip()
    if not title or not content:
        raise HTTPException(status_code=400, detail="Memo title and content are required")
    memo_id = str(data.get("id") or f"memo_{secrets.token_hex(6)}")
    memo_type = str(data.get("memo_type") or "comparison").strip()[:32]
    book_ids = [_require_valid_book_id(b) for b in (data.get("book_ids") or []) if b]
    model = str(data.get("model") or "").strip()
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO project_memos (id, project_id, title, memo_type, book_ids, content, model, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    memo_type = excluded.memo_type,
                    content = excluded.content,
                    updated_at = excluded.updated_at
                WHERE project_memos.project_id = excluded.project_id
                """,
                (memo_id, project_id, title, memo_type, json.dumps(book_ids), content, model, now_iso, now_iso),
            )
            conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now_iso, project_id))
        row = conn.execute("SELECT * FROM project_memos WHERE id = ? AND project_id = ?", (memo_id, project_id)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=409, detail="Memo ID belongs to another project")
    return {"ok": True, "memo": dict(row)}


@app.delete("/api/projects/{project_id}/memos/{memo_id}")
def api_delete_project_memo(project_id: str, memo_id: str):
    project_id = _require_valid_book_id(project_id)
    conn = get_db()
    try:
        with conn:
            conn.execute("DELETE FROM project_memos WHERE id = ? AND project_id = ?", (memo_id, project_id))
    finally:
        conn.close()
    return {"ok": True}


@app.get("/api/projects/{project_id}/export.zip")
def api_export_project_zip(project_id: str):
    project_id = _require_valid_book_id(project_id)
    conn = get_db()
    try:
        prow = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not prow:
            return JSONResponse({"error": "Project not found", "code": "NOT_FOUND"}, status_code=404)
        brows = conn.execute(
            """
            SELECT b.* FROM project_books pb
            JOIN books b ON b.id = pb.book_id
            WHERE pb.project_id = ?
            ORDER BY b.author ASC, b.title ASC
            """,
            (project_id,),
        ).fetchall()
        books = [dict(r) for r in brows]
        anns_by_book: Dict[str, List[dict]] = {}
        for b in books:
            arows = conn.execute(
                "SELECT * FROM annotations WHERE book_id = ? ORDER BY chapter_index ASC, created_at ASC",
                (b["id"],),
            ).fetchall()
            anns_by_book[b["id"]] = [dict(a) for a in arows]
        mrows = conn.execute(
            "SELECT * FROM project_memos WHERE project_id = ? ORDER BY created_at ASC",
            (project_id,),
        ).fetchall()
        memos = [dict(m) for m in mrows]
    finally:
        conn.close()

    zip_bytes = build_project_export_zip(dict(prow), books, anns_by_book, memos)
    safe_name = re.sub(r"[^A-Za-z0-9._ -]+", "_", prow["name"]).strip() or "project"
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": _content_disposition_attachment(f"{safe_name} - Folio Dossier.zip")},
    )


# --- Gemini Endpoints ---


@app.post("/api/books/{book_id}/argument-map")
def api_argument_map(book_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    book_id = _require_valid_book_id(book_id)
    data = body or {}
    ch_idx = int(data.get("chapter_index", 0))
    force = bool(data.get("force", False))

    if not force:
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT map_json, model, created_at FROM argument_maps WHERE book_id = ? AND chapter_index = ?",
                (book_id, ch_idx),
            ).fetchone()
            if row:
                return {
                    "map": json.loads(row["map_json"]),
                    "model": row["model"],
                    "chapter_index": ch_idx,
                    "cached": True,
                    "created_at": row["created_at"],
                }
        finally:
            conn.close()

    book = ensure_book_downloaded_and_parsed(book_id)
    chapters = (book.get("manifest") or {}).get("chapters") or []
    if ch_idx < 0 or ch_idx >= len(chapters):
        return JSONResponse({"error": "Invalid chapter index", "code": "ERROR"}, status_code=400)
    ch = chapters[ch_idx]
    _, ch_text = get_chapter_plain_text(book_id, ch)
    if len(ch_text) > 250000:
        ch_text = ch_text[:250000] + "\n...[truncated]..."

    model = get_setting("gemini_model", "gemini-4-helium")
    prompt = (
        f'Analyze the following chapter from "{book.get("title") or book.get("name")}" '
        f"(Section: {ch.get('title')}) and extract a structured argument map.\n\n"
        "Return ONLY raw JSON (no markdown code fences) with this exact schema:\n"
        "{\n"
        '  "thesis": "1-3 sentence synthesis of the chapter core thesis",\n'
        '  "key_claims": [{"claim": "...", "role": "Intervention|Evidence|Synthesis", "quote": "exact 8-18 word verbatim substring from the text"}],\n'
        '  "key_terms": [{"term": "...", "definition": "...", "quote": "exact 8-18 word verbatim substring from the text"}],\n'
        '  "critiques": [{"target": "...", "critique": "...", "quote": "exact 8-18 word verbatim substring from the text"}]\n'
        "}\n\n"
        "Every `quote` MUST be copied verbatim from the chapter text below so the reader can jump directly to it.\n\n"
        f"CHAPTER TEXT:\n{ch_text}"
    )
    res = call_gemini_interactions_api(prompt=prompt, model=model)
    raw_out = (res.get("output_text") or "").strip()
    raw_out = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_out, flags=re.I | re.S).strip()
    try:
        parsed_map = json.loads(raw_out)
    except Exception:
        parsed_map = {"thesis": raw_out, "key_claims": [], "key_terms": [], "critiques": []}

    used_model = res.get("model", model)
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO argument_maps (book_id, chapter_index, map_json, model, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(book_id, chapter_index) DO UPDATE SET
                    map_json = excluded.map_json,
                    model = excluded.model,
                    created_at = excluded.created_at
                """,
                (book_id, ch_idx, json.dumps(parsed_map, ensure_ascii=False), used_model, now_iso),
            )
    finally:
        conn.close()

    return {"map": parsed_map, "model": used_model, "chapter_index": ch_idx, "cached": False, "created_at": now_iso}


def _build_book_comparison_prompt(book_ids: List[str], topic: str) -> tuple[str, str]:
    conn = get_db()
    try:
        book_contexts = []
        for bid in book_ids[:3]:
            brow = conn.execute("SELECT * FROM books WHERE id = ?", (bid,)).fetchone()
            if not brow:
                continue
            bdict = dict(brow)
            anns = conn.execute(
                "SELECT chapter_title, page_number, color, selected_text, note FROM annotations WHERE book_id = ? AND COALESCE(deleted_at, '') = '' LIMIT 15",
                (bid,),
            ).fetchall()
            ann_lines = [
                f'- [{a["color"]}] ({a["chapter_title"]} {a["page_number"] or ""}): "{a["selected_text"][:220]}"'
                + (f" — Note: {a['note']}" if a["note"] else "")
                for a in anns
            ]
            passages = []
            if bdict.get("downloaded"):
                hits = search_book_passages_fts(bid, topic, max_results=4)
                passages = [f"- ({h['chapter_title']}): {h['snippet'][:350]}" for h in hits]
            ctx = (
                f"BOOK: {bdict.get('title') or bdict.get('name')} by {bdict.get('author') or 'Unknown'}\n"
                "Highlights:\n" + ("\n".join(ann_lines) if ann_lines else "(none)") + "\n"
                "Relevant Passages:\n" + ("\n".join(passages) if passages else "(book not cached locally yet)")
            )
            book_contexts.append(ctx)
    finally:
        conn.close()

    model = get_setting("gemini_model", "gemini-4-helium")
    prompt = (
        f'Compare how the following books approach the concept/question: "{topic}".\n'
        "Structure your response in clear Markdown with:\n"
        "1. Core Theses & Framings\n2. Key Points of Agreement & Divergence\n3. Cited Passages & Concepts from Each Work\n\n"
        + "\n\n---\n\n".join(book_contexts)
    )
    return prompt, model


@app.post("/api/gemini/compare")
def api_gemini_compare(body: Optional[Dict[str, Any]] = Body(default=None)):
    data = body or {}
    book_ids = [_require_valid_book_id(bid) for bid in (data.get("book_ids") or [])[:3]]
    topic = (data.get("topic") or "").strip()
    if len(book_ids) < 2 or not topic:
        return JSONResponse({"error": "Provide at least 2 book_ids and a topic", "code": "ERROR"}, status_code=400)

    prompt, model = _build_book_comparison_prompt(book_ids, topic)
    res = call_gemini_interactions_api(prompt=prompt, model=model)
    return {"comparison": res.get("output_text", ""), "model": res.get("model", model)}


@app.post("/api/gemini/compare/stream")
async def api_gemini_compare_stream(request: Request):
    data = await _read_json_body(request)
    book_ids = [_require_valid_book_id(bid) for bid in (data.get("book_ids") or [])[:3]]
    topic = (data.get("topic") or "").strip()
    if len(book_ids) < 2 or not topic:
        return JSONResponse({"error": "Provide at least 2 book_ids and a topic", "code": "ERROR"}, status_code=400)

    prompt, model = await asyncio.to_thread(_build_book_comparison_prompt, book_ids, topic)

    def _event_gen():
        try:
            final_res = None
            for ev_type, payload in stream_gemini_interactions_api(prompt=prompt, model=model):
                if ev_type == "delta":
                    yield f"data: {json.dumps({'type': 'delta', 'text': payload}, ensure_ascii=False)}\n\n"
                elif ev_type == "done":
                    final_res = payload
            if final_res is not None:
                text = (final_res.get("output_text") or "").strip()
                if not text:
                    raise RuntimeError("Gemini returned an empty response. Please try again or switch models in Settings.")
                yield f"data: {json.dumps({'type': 'done', 'comparison': text, 'model': final_res.get('model', model)}, ensure_ascii=False)}\n\n"
        except RuntimeError as err:
            code = "MISSING_API_KEY" if "MISSING_API_KEY" in str(err) else "ERROR"
            msg = (
                "Gemini API key is required. Click the Settings (Key) button in the top bar to enter your GEMINI_API_KEY."
                if code == "MISSING_API_KEY"
                else str(err)
            )
            print(f"Gemini compare stream error: {msg}", file=sys.stderr, flush=True)
            yield f"data: {json.dumps({'type': 'error', 'error': msg, 'code': code}, ensure_ascii=False)}\n\n"
        except Exception as exc:
            print(f"Gemini compare stream exception: {exc}", file=sys.stderr, flush=True)
            yield f"data: {json.dumps({'type': 'error', 'error': str(exc), 'code': 'ERROR'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/books/{book_id}/report")
def api_book_report(book_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    book_id = _require_valid_book_id(book_id)
    data = body or {}
    mode = data.get("mode") or "structured"
    book = ensure_book_downloaded_and_parsed(book_id)
    conn = get_db()
    try:
        anns = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM annotations WHERE book_id = ? AND COALESCE(deleted_at, '') = '' ORDER BY chapter_index ASC, created_at ASC",
                (book_id,),
            ).fetchall()
        ]
    finally:
        conn.close()

    if not anns:
        return JSONResponse(
            {"error": "No highlights found for this book yet. Highlight some passages first!", "code": "ERROR"},
            status_code=400,
        )

    grouped_lines = [
        f"# Reading Report: {book.get('title') or book.get('name')}",
        f"**Author:** {book.get('author') or 'Unknown'}  ",
        f"**Generated:** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} · **Total Highlights:** {len(anns)}",
        "",
    ]

    for c_key, meta in HIGHLIGHT_SCHEMA.items():
        items = [a for a in anns if (a.get("color") or "yellow").lower() == c_key]
        grouped_lines.append(f"## {meta['label']} ({c_key.capitalize()} — {len(items)})")
        grouped_lines.append(f"*{meta['description']}*")
        grouped_lines.append("")
        if not items:
            grouped_lines.append("_No passages highlighted in this category yet._")
            grouped_lines.append("")
        else:
            for it in items:
                ch_label = it.get("chapter_title") or f"Section {it.get('chapter_index', 0) + 1}"
                pg_label = f", {it['page_number']}" if it.get("page_number") else ""
                grouped_lines.append(f'- **[{ch_label}{pg_label}]** "{it.get("selected_text", "").strip()}"')
                if it.get("note"):
                    grouped_lines.append(f"  - **Reader Note:** {it['note'].strip()}")
                if it.get("gemini_response"):
                    grouped_lines.append(f"  - **Gemini Note:** {it['gemini_response'].strip()}")
            grouped_lines.append("")

    structured_md = "\n".join(grouped_lines)

    if mode == "gemini":
        model = data.get("model") or get_setting("gemini_model", "gemini-4-helium")
        template = (data.get("template") or "synthesis").strip().lower()
        if template == "abductive_source_note":
            sys_inst = (
                f'You are a critical social-scientific research collaborator drafting a rigorous Abductive Source Note for "{book.get("title")}" by {book.get("author")}.\n'
                "Every factual claim or attribution MUST be grounded strictly in the reader's verbatim highlights below with exact chapter/page citations. Never invent quotes.\n"
                "Structure the Source Note in Markdown with these sections:\n"
                "1. **Core Argument, Stakes & Problematization** (what puzzle or orthodoxy the author intervenes against, from Blue & Yellow highlights)\n"
                "2. **Method, Empirical Base & Evidentiary Limits** (what evidence/archive the author relies on, and what remains unexamined or bounded)\n"
                "3. **Key Concepts, Definitions & Operationalizations** (structured glossary from Green highlights + concept tags)\n"
                "4. **Interlocutors & Critiques of Scholarship** (who the author argues against and why, from Red highlights)\n"
                "5. **Tensions, Silences & Reader Concerns** (unpack Grey highlights, conceptual friction, and open abductive questions for further inquiry)\n"
                "6. **Usable Takeaways for Writing** (3–5 tight, citable points ready to drop into an essay or monograph)."
            )
        elif template == "symptomatic_critique":
            sys_inst = (
                f'You are a critical theorist conducting a Symptomatic Reading & Conceptual Audit of "{book.get("title")}" by {book.get("author")}.\n'
                "Ground every observation strictly in the reader's verbatim highlights and notes below (cite chapter/page).\n"
                "Structure the audit in Markdown with:\n"
                "1. **Organizing Dualisms & Residual Categories** (where the text relies on binaries or leaves explanatory remainders)\n"
                "2. **Conceptual Drift & Mediations** (how key terms from Green/Blue highlights shift across contexts)\n"
                "3. **Productive Contradictions & Unresolved Tensions** (especially unpacking Red critiques and Grey concerns)\n"
                "4. **Determinate Negation: What a Stronger Reconceptualization Would Require**."
            )
        else:
            sys_inst = (
                f'You are an expert academic research assistant generating a formal Reading Report for "{book.get("title")}" by {book.get("author")}.\n'
                "The reader uses a strict 5-color analytical coding system:\n"
                "- BLUE (Critical Points): Key interventions or important components of the overall argument.\n"
                "- YELLOW (Significant Points): Main ideas of paragraphs and supporting claims.\n"
                "- RED (Critiques): The author's critiques of other scholarship and interlocutors.\n"
                "- GREEN (Definitions): Key terms or operationalization of key variables.\n"
                "- GREY (Concerns): Passages the reader disagrees with or finds confusing/ambiguous.\n\n"
                "Synthesize the reader's color-coded highlights and notes into an executive scholarly Reading Report with dedicated sections:\n"
                "1. **Core Thesis & Critical Interventions (from Blue & Yellow highlights)**\n"
                "2. **Lexicon: Definitions & Operationalization of Key Variables (from Green highlights)**\n"
                "3. **Historiographical & Theoretical Critiques: What the Author Says About Other Scholars (from Red highlights)**\n"
                "4. **Critical Tensions, Concerns & Clarifications (addressing Grey highlights — unpack any confusing passages and evaluate the reader's disagreements)**\n"
                "Quote directly from the reader's highlights and cite the chapter/section titles."
            )
        try:
            gem_res = call_gemini_interactions_api(
                prompt=f"Here are all of the reader's color-coded highlights and notes for the book:\n\n{structured_md}\n\nPlease generate the requested scholarly report.",
                system_instruction=sys_inst,
                model=model,
            )
            final_report = gem_res["output_text"] + "\n\n---\n\n" + structured_md
        except RuntimeError as err:
            if "MISSING_API_KEY" in str(err):
                return JSONResponse(
                    {
                        "error": "Gemini API key is required for AI synthesis. Use 'Instant Report' or set your Gemini API key in Settings.",
                        "code": "MISSING_API_KEY",
                    },
                    status_code=401,
                )
            raise
    else:
        final_report = structured_md

    set_setting(f"report_{book_id}", final_report)
    return {"report_markdown": final_report, "mode": mode}


def _build_gemini_chat_context(book_id: str, body: dict):
    question = (body.get("question") or "").strip()
    selected_text = (body.get("selected_text") or "").strip()
    action = body.get("action") or "ask"
    chapter_index = int(body.get("chapter_index", 0))
    scope = body.get("scope") or "chapter"
    prev_id = (body.get("previous_interaction_id") or "").strip()
    model = body.get("model") or get_setting("gemini_model", "gemini-4-helium")

    book = ensure_book_downloaded_and_parsed(book_id)
    chapters = (book.get("manifest") or {}).get("chapters") or []
    ch_title, ch_text = ("", "")
    if 0 <= chapter_index < len(chapters):
        ch_title, ch_text = get_chapter_plain_text(book_id, chapters[chapter_index])

    conn = get_db()
    try:
        anns = [
            dict(r)
            for r in conn.execute(
                "SELECT chapter_title, color, selected_text, note FROM annotations WHERE book_id = ? AND COALESCE(deleted_at, '') = '' ORDER BY chapter_index ASC, created_at ASC LIMIT 30",
                (book_id,),
            ).fetchall()
        ]
    finally:
        conn.close()

    sys_parts = [
        f'You are an insightful, rigorous academic and literary reading companion helping a reader study the book "{book.get("title")}" by {book.get("author")}.',
        f'Current Chapter ({chapter_index + 1}): "{ch_title}".',
        "Quote or reference specific concepts from the provided text accurately, and keep explanations clear, well-structured, and directly helpful.",
    ]

    context_blocks = []
    if selected_text:
        context_blocks.append(f'=== SELECTED PASSAGE ===\n"{selected_text}"')
    if scope in ("chapter", "book") and ch_text:
        ch_slice = ch_text[:250000] + ("\n...[truncated]..." if len(ch_text) > 250000 else "")
        context_blocks.append(f"=== CURRENT CHAPTER TEXT ({ch_title}) ===\n{ch_slice}")
    if scope == "book" and (question or selected_text):
        search_q = f"{question} {selected_text[:200]}".strip()
        matches = search_book_passages_fts(book_id, search_q, max_results=6)
        if matches:
            passages_str = "\n\n".join(f"[{m['chapter_title']}]: {m['snippet']}" for m in matches)
            context_blocks.append(f"=== RELEVANT PASSAGES ACROSS THE BOOK ===\n{passages_str}")
    if anns:
        ann_lines = []
        for a in anns[:25]:
            c_key = (a.get("color") or "yellow").lower()
            c_meta = HIGHLIGHT_SCHEMA.get(c_key, {"short": c_key.upper()})
            line = f'- [{c_key.upper()} / {c_meta["short"]}] ({a["chapter_title"]}): "{a["selected_text"][:260]}"'
            if a.get("note"):
                line += f" | Reader Note: {a['note']}"
            ann_lines.append(line)
        context_blocks.append(
            "=== READER'S COLOR-CODED HIGHLIGHTS & NOTES ===\n"
            "(System: Blue=Critical Points/Interventions, Yellow=Significant Main Ideas, Red=Author's Critiques of Other Scholarship, Green=Definitions/Operationalization, Grey=Reader's Concerns/Disagreements/Confusion)\n"
            + "\n".join(ann_lines)
        )

    if action == "explain" and not question:
        user_task = "Explain the selected passage in clear detail. Unpack its key terms, theoretical or narrative context within this chapter, and why it matters to the author's broader argument."
    elif action == "summarize" and not question:
        if selected_text:
            user_task = "Summarize the core argument and key takeaways of this selected passage concisely."
        else:
            user_task = f"Provide a structured summary of the key arguments, themes, and structure of this chapter ({ch_title})."
    elif action == "critique" and not question:
        user_task = "Analyze the assumptions, theoretical framing, and potential tensions or counterarguments in this passage."
    else:
        user_task = question or "Explain this passage."

    full_prompt = "\n\n".join(context_blocks + [f"=== READER REQUEST ===\n{user_task}"])
    return {
        "full_prompt": full_prompt,
        "system_instruction": "\n".join(sys_parts),
        "model": model,
        "prev_id": prev_id,
        "user_task": user_task,
        "selected_text": selected_text,
        "chapter_index": chapter_index,
    }


def _save_gemini_chat_turn(book_id: str, ctx: dict, gem_res: dict) -> dict:
    now_iso = datetime.now(timezone.utc).isoformat()
    turn_id = secrets.token_hex(8)
    user_msg_id = f"chat_{turn_id}_u"
    asst_msg_id = f"chat_{turn_id}_a"
    used_model = gem_res.get("model") or ctx["model"]

    conn = get_db()
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO chats (id, book_id, chapter_index, role, content, selected_text, interaction_id, model, created_at)
                VALUES (?, ?, ?, 'user', ?, ?, ?, ?, ?)
                """,
                (user_msg_id, book_id, ctx["chapter_index"], ctx["user_task"], ctx["selected_text"], ctx["prev_id"], used_model, now_iso),
            )
            conn.execute(
                """
                INSERT INTO chats (id, book_id, chapter_index, role, content, selected_text, interaction_id, model, created_at)
                VALUES (?, ?, ?, 'assistant', ?, ?, ?, ?, ?)
                """,
                (asst_msg_id, book_id, ctx["chapter_index"], gem_res["output_text"], ctx["selected_text"], gem_res["id"], used_model, now_iso),
            )
    finally:
        conn.close()

    return {
        "interaction_id": gem_res["id"],
        "answer": gem_res["output_text"],
        "model": used_model,
        "user_message": {
            "id": user_msg_id,
            "role": "user",
            "content": ctx["user_task"],
            "selected_text": ctx["selected_text"],
            "chapter_index": ctx["chapter_index"],
            "created_at": now_iso,
        },
        "assistant_message": {
            "id": asst_msg_id,
            "role": "assistant",
            "content": gem_res["output_text"],
            "selected_text": ctx["selected_text"],
            "interaction_id": gem_res["id"],
            "model": used_model,
            "chapter_index": ctx["chapter_index"],
            "created_at": now_iso,
        },
    }


@app.post("/api/books/{book_id}/gemini/stream")
async def api_book_gemini_stream(book_id: str, request: Request):
    book_id = _require_valid_book_id(book_id)
    body = await _read_json_body(request)
    ctx = await asyncio.to_thread(_build_gemini_chat_context, book_id, body)

    def _event_gen():
        try:
            final_res = None
            for ev_type, payload in stream_gemini_interactions_api(
                prompt=ctx["full_prompt"],
                system_instruction=ctx["system_instruction"],
                model=ctx["model"],
                previous_interaction_id=ctx["prev_id"],
            ):
                if ev_type == "delta":
                    yield f"data: {json.dumps({'type': 'delta', 'text': payload}, ensure_ascii=False)}\n\n"
                elif ev_type == "done":
                    final_res = payload
            if final_res is not None:
                if not (final_res.get("output_text") or "").strip():
                    raise RuntimeError("Gemini returned an empty response. Please try again or switch models in Settings.")
                saved = _save_gemini_chat_turn(book_id, ctx, final_res)
                yield f"data: {json.dumps({'type': 'done', **saved}, ensure_ascii=False)}\n\n"
        except RuntimeError as err:
            code = "MISSING_API_KEY" if "MISSING_API_KEY" in str(err) else "ERROR"
            msg = (
                "Gemini API key is required. Click the Settings (Key) button in the top bar to enter your GEMINI_API_KEY."
                if code == "MISSING_API_KEY"
                else str(err)
            )
            print(f"Gemini stream error ({book_id}): {msg}", file=sys.stderr, flush=True)
            yield f"data: {json.dumps({'type': 'error', 'error': msg, 'code': code}, ensure_ascii=False)}\n\n"
        except Exception as exc:
            print(f"Gemini stream exception ({book_id}): {exc}", file=sys.stderr, flush=True)
            yield f"data: {json.dumps({'type': 'error', 'error': str(exc), 'code': 'ERROR'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/books/{book_id}/gemini")
def api_book_gemini(book_id: str, body: Optional[Dict[str, Any]] = Body(default=None)):
    book_id = _require_valid_book_id(book_id)
    ctx = _build_gemini_chat_context(book_id, body or {})
    try:
        gem_res = call_gemini_interactions_api(
            prompt=ctx["full_prompt"],
            system_instruction=ctx["system_instruction"],
            model=ctx["model"],
            previous_interaction_id=ctx["prev_id"],
        )
    except RuntimeError as err:
        if "MISSING_API_KEY" in str(err):
            return JSONResponse(
                {
                    "error": "Gemini API key is required. Click the Settings (Key) button in the top bar to enter your GEMINI_API_KEY.",
                    "code": "MISSING_API_KEY",
                },
                status_code=401,
            )
        raise
    if not (gem_res.get("output_text") or "").strip():
        return JSONResponse(
            {"error": "Gemini returned an empty response. Please try again or switch models in Settings."},
            status_code=502,
        )
    return _save_gemini_chat_turn(book_id, ctx, gem_res)


@app.delete("/api/books/{book_id}/chats")
def api_delete_chats(book_id: str):
    book_id = _require_valid_book_id(book_id)
    conn = get_db()
    try:
        with conn:
            conn.execute("DELETE FROM chats WHERE book_id = ?", (book_id,))
    finally:
        conn.close()
    return {"ok": True}


# --- ZIP-Direct EPUB Resource Server ---


@app.get("/epub/{book_id}/{rel_path:path}")
def serve_epub_resource(book_id: str, rel_path: str):
    book_id = _require_valid_book_id(book_id)
    res = read_epub_resource(book_id, rel_path)
    if not res:
        return Response(content="EPUB resource not found", status_code=404)
    raw, ctype = res
    headers = {"Cache-Control": "private, max-age=86400"}
    if ctype.startswith("text/html"):
        headers["Content-Security-Policy"] = "script-src 'none'; object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
    return Response(
        content=raw,
        media_type=ctype,
        headers=headers,
    )


@app.get("/pdf/{book_id}/book.pdf")
def serve_pdf_file(book_id: str):
    book_id = _require_valid_book_id(book_id)
    books_root = BOOKS_DIR.resolve()
    pdf_path = (BOOKS_DIR / book_id / "book.pdf").resolve()
    if not pdf_path.is_relative_to(books_root):
        return Response(content="Forbidden", status_code=403)
    if not pdf_path.is_file():
        ensure_book_downloaded_and_parsed(book_id)
    if not pdf_path.is_file():
        return Response(content="PDF not found", status_code=404)
    return FileResponse(
        path=str(pdf_path),
        media_type="application/pdf",
        headers={"Cache-Control": "private, max-age=86400"},
    )


# --- Static Frontend Files ---


@app.get("/")
@app.get("/index.html")
def serve_index():
    target = STATIC_DIR / "index.html"
    if not target.is_file():
        return Response(content="index.html not found", status_code=404)
    return FileResponse(
        path=str(target),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/{rel_path:path}")
def serve_static(rel_path: str):
    target = (STATIC_DIR / rel_path).resolve()
    if not target.is_relative_to(STATIC_DIR.resolve()):
        return Response(content="Forbidden", status_code=403)
    if not target.is_file():
        return Response(content="File not found", status_code=404)
    ctype, _ = mimetypes.guess_type(str(target))
    return FileResponse(
        path=str(target),
        media_type=ctype or "text/plain; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )
