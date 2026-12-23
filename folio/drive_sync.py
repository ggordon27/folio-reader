"""Google Drive annotation 3-way sync, companion file upload/download, and Google Doc export."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict

from .config import BASE_DIR, GDRIVE_BIN
from .db import (
    delete_annotation_fts,
    get_db,
    get_setting,
    parse_concept_tags,
    parse_pdf_page_number,
    set_setting,
    upsert_annotation_fts,
)
from .drive_client import (
    drive_rest_download,
    drive_rest_find_by_name,
    drive_rest_upload_file,
    has_drive_oauth,
    run_gdrive,
)
from .export import companion_filename_for, format_annotations_markdown

_SYNC_LOCKS_GUARD = threading.Lock()
_BOOK_SYNC_LOCKS: Dict[str, threading.Lock] = {}

_AUTO_SYNC_TIMERS: Dict[str, threading.Timer] = {}
_AUTO_SYNC_LOCK = threading.Lock()


def _get_book_sync_lock(book_id: str) -> threading.Lock:
    with _SYNC_LOCKS_GUARD:
        lock = _BOOK_SYNC_LOCKS.get(book_id)
        if lock is None:
            lock = threading.Lock()
            _BOOK_SYNC_LOCKS[book_id] = lock
        return lock


def merge_remote_annotations_payload(book_id: str, data: dict, comp_id: str = "") -> dict:
    """
    3-way merges a remote `.annotations.json` payload into local SQLite using per-record
    `updated_at` / `deleted_at` timestamps so edits and deletions across devices never clobber each other.
    Also merges bookmarks, book tags, reading_report, and newer reading position.
    """
    if not isinstance(data, dict):
        return {"merged": 0, "deleted": 0, "bookmarks_added": 0}

    now_iso = datetime.now(timezone.utc).isoformat()
    remote_anns = data.get("annotations") or []
    remote_deleted = data.get("deleted_annotations") or []
    remote_bookmarks = data.get("bookmarks") or []
    remote_tags = data.get("tags") or []
    remote_report = (data.get("reading_report") or "").strip()
    remote_synced_at = str(data.get("synced_at") or "")
    remote_opened_at = str(data.get("last_opened_at") or remote_synced_at)

    merged_count = 0
    deleted_count = 0
    bookmarks_added = 0

    conn = get_db()
    try:
        book_row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book_row:
            return {"merged": 0, "deleted": 0, "bookmarks_added": 0}
        book = dict(book_row)
        local_rows = conn.execute("SELECT * FROM annotations WHERE book_id = ?", (book_id,)).fetchall()
        local_by_id = {r["id"]: dict(r) for r in local_rows}

        with conn:
            if comp_id:
                conn.execute(
                    "UPDATE books SET annotations_drive_id = COALESCE(NULLIF(?, ''), annotations_drive_id) WHERE id = ?",
                    (comp_id, book_id),
                )

            # 1. Merge remote active annotations
            for ra in remote_anns:
                aid = str(ra.get("id") or "").strip()
                if not aid:
                    continue
                r_upd = str(ra.get("updated_at") or ra.get("created_at") or "")
                local = local_by_id.get(aid)
                l_ts = max(str(local.get("updated_at") or ""), str(local.get("deleted_at") or "")) if local else ""

                if local is None or r_upd > l_ts:
                    raw_pdf_pg = int(ra.get("pdf_page") or 0) or parse_pdf_page_number(ra.get("page_number") or "")
                    tags_json = json.dumps(parse_concept_tags(ra.get("tags")), ensure_ascii=False)
                    conn.execute(
                        """
                        INSERT INTO annotations
                        (id, book_id, chapter_index, chapter_href, chapter_title, page_number, pdf_page,
                         selected_text, note, gemini_response, color, occurrence_index, tags, deleted_at, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            page_number = COALESCE(NULLIF(excluded.page_number, ''), annotations.page_number),
                            pdf_page = CASE WHEN excluded.pdf_page > 0 THEN excluded.pdf_page ELSE annotations.pdf_page END,
                            note = excluded.note,
                            gemini_response = excluded.gemini_response,
                            color = excluded.color,
                            tags = excluded.tags,
                            deleted_at = '',
                            updated_at = excluded.updated_at
                        WHERE annotations.book_id = excluded.book_id
                        """,
                        (
                            aid,
                            book_id,
                            int(ra.get("chapter_index") or 0),
                            ra.get("chapter_href", ""),
                            ra.get("chapter_title", ""),
                            ra.get("page_number", ""),
                            raw_pdf_pg,
                            ra.get("selected_text", ""),
                            ra.get("note", ""),
                            ra.get("gemini_response", ""),
                            ra.get("color", "yellow"),
                            int(ra.get("occurrence_index") or 0),
                            tags_json,
                            ra.get("created_at", now_iso),
                            r_upd or now_iso,
                        ),
                    )
                    upsert_annotation_fts({**ra, "id": aid, "book_id": book_id}, conn=conn)
                    merged_count += 1

            # 2. Apply remote deletion tombstones (only if newer than local edit)
            for rd in remote_deleted:
                aid = str(rd.get("id") or "").strip()
                r_del = str(rd.get("deleted_at") or rd.get("updated_at") or "")
                if not aid or not r_del:
                    continue
                local = local_by_id.get(aid)
                if local:
                    l_ts = max(str(local.get("updated_at") or ""), str(local.get("deleted_at") or ""))
                    if r_del > l_ts and not local.get("deleted_at"):
                        conn.execute(
                            "UPDATE annotations SET deleted_at = ?, updated_at = ? WHERE id = ? AND book_id = ?",
                            (r_del, r_del, aid, book_id),
                        )
                        delete_annotation_fts(aid, conn=conn)
                        deleted_count += 1

            # 3. Merge bookmarks (union by id)
            for bm in remote_bookmarks:
                bm_id = str(bm.get("id") or "").strip()
                if not bm_id:
                    continue
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO bookmarks
                    (id, book_id, chapter_index, chapter_title, scroll_percent, label, excerpt, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bm_id,
                        book_id,
                        int(bm.get("chapter_index") or 0),
                        bm.get("chapter_title", ""),
                        float(bm.get("scroll_percent") or 0.0),
                        bm.get("label", ""),
                        bm.get("excerpt", ""),
                        bm.get("created_at", now_iso),
                    ),
                )
                if cur.rowcount > 0:
                    bookmarks_added += 1

            # 4. Merge book-level tags (union)
            if isinstance(remote_tags, list) and remote_tags:
                try:
                    local_tags = json.loads(book.get("tags") or "[]")
                    if not isinstance(local_tags, list):
                        local_tags = []
                except Exception:
                    local_tags = []
                merged_tags = list(local_tags)
                for t in remote_tags:
                    ts = str(t or "").strip()
                    if ts and ts not in merged_tags:
                        merged_tags.append(ts)
                if len(merged_tags) > len(local_tags):
                    conn.execute("UPDATE books SET tags = ? WHERE id = ?", (json.dumps(merged_tags, ensure_ascii=False), book_id))

            # 5. Restore reading position if remote is newer than local last_opened_at
            local_opened = str(book.get("last_opened_at") or "")
            if remote_opened_at and (not local_opened or remote_opened_at > local_opened):
                if "last_chapter_index" in data or "scroll_percent" in data:
                    r_ch = int(data.get("last_chapter_index") or 0)
                    r_sc = float(data.get("scroll_percent") or 0.0)
                    conn.execute(
                        "UPDATE books SET last_chapter_index = ?, scroll_percent = ? WHERE id = ?",
                        (r_ch, r_sc, book_id),
                    )
    finally:
        conn.close()

    # 6. Restore reading_report if missing locally or remote is newer
    if remote_report:
        local_report = get_setting(f"report_{book_id}", "").strip()
        if not local_report or (remote_synced_at and remote_synced_at > str(book.get("last_synced_at") or "")):
            set_setting(f"report_{book_id}", remote_report)

    return {"merged": merged_count, "deleted": deleted_count, "bookmarks_added": bookmarks_added}


def try_import_annotations_from_drive(book_id: str, epub_name: str, force_merge: bool = False) -> dict:
    """Pulls companion .annotations.json from Drive (if present) and 3-way merges it into local SQLite."""
    conn = get_db()
    try:
        brow = conn.execute("SELECT parent_folder_id, annotations_drive_id FROM books WHERE id = ?", (book_id,)).fetchone()
        parent_id = (brow["parent_folder_id"] or "") if brow else ""
        known_comp_id = (brow["annotations_drive_id"] or "") if brow else ""
    finally:
        conn.close()

    comp_name = companion_filename_for(epub_name, ".annotations.json")
    tmp_path = ""
    try:
        comp_id = known_comp_id
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            tmp_path = tf.name
        downloaded_ok = False
        if has_drive_oauth():
            if not comp_id:
                comp_id = drive_rest_find_by_name(comp_name, parent_id=parent_id)
            if not comp_id:
                return {"merged": 0, "deleted": 0, "bookmarks_added": 0}
            drive_rest_download(comp_id, Path(tmp_path))
            downloaded_ok = os.path.exists(tmp_path)
        elif os.path.exists(GDRIVE_BIN):
            if not comp_id:
                proc = run_gdrive(["readonly", "search", "--name-exact", comp_name, "--json"], timeout=30)
                if proc.returncode != 0:
                    return {"merged": 0, "deleted": 0, "bookmarks_added": 0}
                files = json.loads(proc.stdout or "[]")
                if not files:
                    return {"merged": 0, "deleted": 0, "bookmarks_added": 0}
                comp_id = files[0]["id"]
            dl = run_gdrive(["readonly", "download", comp_id, "--out", tmp_path], timeout=30)
            downloaded_ok = dl.returncode == 0 and os.path.exists(tmp_path)
        else:
            return {"merged": 0, "deleted": 0, "bookmarks_added": 0}

        if downloaded_ok:
            data = json.loads(Path(tmp_path).read_text(encoding="utf-8"))
            return merge_remote_annotations_payload(book_id, data, comp_id=comp_id)
    except Exception as e:
        print(f"Optional Drive annotation merge notice: {e}", file=sys.stderr)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
    return {"merged": 0, "deleted": 0, "bookmarks_added": 0}


def sync_annotations_to_drive(book_id: str) -> dict:
    """Pulls & 3-way merges remote edits, then uploads companion .annotations.json and - Notes.md to Drive."""
    with _get_book_sync_lock(book_id):
        return _sync_annotations_to_drive_locked(book_id)


def _sync_annotations_to_drive_locked(book_id: str) -> dict:
    conn = get_db()
    try:
        book_row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book_row:
            raise ValueError("Book not found")
        book = dict(book_row)
    finally:
        conn.close()

    # Pull & 3-way merge remote companion JSON before uploading so two devices never clobber each other
    try_import_annotations_from_drive(book_id, book["name"], force_merge=True)

    conn = get_db()
    try:
        book = dict(conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone())
        ann_rows = conn.execute(
            "SELECT * FROM annotations WHERE book_id = ? AND COALESCE(deleted_at, '') = '' ORDER BY chapter_index ASC, created_at ASC",
            (book_id,),
        ).fetchall()
        annotations = [dict(r) for r in ann_rows]
        del_rows = conn.execute(
            "SELECT id, deleted_at FROM annotations WHERE book_id = ? AND COALESCE(deleted_at, '') != ''",
            (book_id,),
        ).fetchall()
        deleted_annotations = [{"id": r["id"], "deleted_at": r["deleted_at"]} for r in del_rows]
        bm_rows = conn.execute(
            "SELECT * FROM bookmarks WHERE book_id = ? ORDER BY chapter_index ASC, created_at ASC",
            (book_id,),
        ).fetchall()
        bookmarks = [dict(r) for r in bm_rows]
    finally:
        conn.close()

    parent_id = book.get("parent_folder_id") or ""
    if not parent_id and not has_drive_oauth() and os.path.exists(GDRIVE_BIN):
        info_proc = run_gdrive(["readonly", "info", book_id, "--json"], timeout=30)
        if info_proc.returncode == 0:
            try:
                info_data = json.loads(info_proc.stdout)
                parents = info_data.get("parents") or []
                if parents:
                    parent_id = parents[0]
            except Exception:
                pass

    json_filename = companion_filename_for(book["name"], ".annotations.json")
    md_filename = companion_filename_for(book["name"], " - Notes.md")
    try:
        book_tags = json.loads(book.get("tags") or "[]")
        if not isinstance(book_tags, list):
            book_tags = []
    except Exception:
        book_tags = []
    saved_report = get_setting(f"report_{book_id}", "").strip()

    payload = {
        "schema_version": 2,
        "book_id": book_id,
        "book_name": book["name"],
        "title": book.get("title"),
        "author": book.get("author"),
        "tags": book_tags,
        "last_chapter_index": book.get("last_chapter_index", 0),
        "scroll_percent": book.get("scroll_percent", 0.0),
        "last_opened_at": book.get("last_opened_at") or "",
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "annotations": annotations,
        "deleted_annotations": deleted_annotations,
        "bookmarks": bookmarks,
        "reading_report": saved_report,
    }

    tmp_dir = Path(tempfile.mkdtemp(prefix="epub_sync_"))
    try:
        json_text = json.dumps(payload, indent=2, ensure_ascii=False)
        md_text = format_annotations_markdown(book, annotations)
        json_bytes = json_text.encode("utf-8")
        md_bytes = md_text.encode("utf-8")

        if has_drive_oauth():
            drive_json_id = book.get("annotations_drive_id") or drive_rest_find_by_name(json_filename, parent_id=parent_id)
            up_res = drive_rest_upload_file(
                json_filename, json_bytes, "application/json", parent_id=parent_id, existing_id=drive_json_id
            )
            drive_json_id = up_res.get("id", drive_json_id)
            md_id = book.get("md_drive_id") or drive_rest_find_by_name(md_filename, parent_id=parent_id)
            md_res = drive_rest_upload_file(
                md_filename, md_bytes, "text/markdown", parent_id=parent_id, existing_id=md_id
            )
            md_id = md_res.get("id", md_id)
            now_iso = datetime.now(timezone.utc).isoformat()
            conn = get_db()
            try:
                with conn:
                    conn.execute(
                        "UPDATE books SET annotations_drive_id = ?, md_drive_id = ?, last_synced_at = ?, annotations_dirty_at = '' WHERE id = ?",
                        (drive_json_id, md_id, now_iso, book_id),
                    )
            finally:
                conn.close()
            return {
                "status": "synced",
                "synced_via": "Google Drive OAuth",
                "annotations_drive_id": drive_json_id,
                "md_drive_id": md_id,
                "json_filename": json_filename,
                "md_filename": md_filename,
                "count": len(annotations),
            }

        json_path = tmp_dir / json_filename
        json_path.write_text(json_text, encoding="utf-8")
        md_path = tmp_dir / md_filename
        md_path.write_text(md_text, encoding="utf-8")

        drive_json_id = book.get("annotations_drive_id") or ""
        if not drive_json_id:
            search_proc = run_gdrive(["readonly", "search", "--name-exact", json_filename, "--json"], timeout=30)
            if search_proc.returncode == 0:
                found = json.loads(search_proc.stdout or "[]")
                if found:
                    drive_json_id = found[0]["id"]

        if drive_json_id:
            up_proc = run_gdrive(
                ["mutate", "update", drive_json_id, str(json_path), "--mime-type", "application/json", "--json"],
                timeout=60,
            )
            if up_proc.returncode != 0:
                drive_json_id = ""

        if not drive_json_id:
            cmd = ["mutate", "upload", str(json_path), "--mime-type", "application/json", "--json"]
            if parent_id:
                cmd.extend(["--parent", parent_id])
            up_proc = run_gdrive(cmd, timeout=60)
            if up_proc.returncode != 0:
                err_msg = up_proc.stderr.strip() or up_proc.stdout.strip()
                if "no credentials" in err_msg.lower() or "auth login" in err_msg.lower():
                    my_drive = None
                    cloud_dir = Path.home() / "Library" / "CloudStorage"
                    if cloud_dir.exists():
                        for gd in sorted(cloud_dir.glob("GoogleDrive-*")):
                            cand = gd / "My Drive"
                            if cand.is_dir():
                                my_drive = cand
                                break
                    if my_drive:
                        folder_rel = (book.get("folder_path") or "").strip("/")
                        target_dir = (my_drive / folder_rel) if (folder_rel and (my_drive / folder_rel).is_dir()) else (my_drive / "Folio Reading Notes")
                    else:
                        target_dir = BASE_DIR / "synced_notes"
                    target_dir.mkdir(parents=True, exist_ok=True)
                    (target_dir / json_filename).write_text(json_text, encoding="utf-8")
                    (target_dir / md_filename).write_text(md_text, encoding="utf-8")

                    now_iso = datetime.now(timezone.utc).isoformat()
                    conn = get_db()
                    try:
                        with conn:
                            conn.execute("UPDATE books SET last_synced_at = ? WHERE id = ?", (now_iso, book_id))
                    finally:
                        conn.close()

                    return {
                        "status": "synced",
                        "synced_via": "Google Drive for Desktop",
                        "local_folder": str(target_dir),
                        "json_filename": json_filename,
                        "md_filename": md_filename,
                        "count": len(annotations),
                    }
                raise RuntimeError(f"Drive upload failed: {err_msg}")
            try:
                up_data = json.loads(up_proc.stdout)
                drive_json_id = up_data.get("id", "")
            except Exception:
                pass

        md_drive_id = ""
        search_md = run_gdrive(["readonly", "search", "--name-exact", md_filename, "--json"], timeout=30)
        if search_md.returncode == 0:
            found_md = json.loads(search_md.stdout or "[]")
            if found_md:
                md_drive_id = found_md[0]["id"]

        if md_drive_id:
            run_gdrive(["mutate", "update", md_drive_id, str(md_path), "--mime-type", "text/markdown"], timeout=60)
        else:
            cmd_md = ["mutate", "upload", str(md_path), "--mime-type", "text/markdown"]
            if parent_id:
                cmd_md.extend(["--parent", parent_id])
            run_gdrive(cmd_md, timeout=60)

        now_iso = datetime.now(timezone.utc).isoformat()
        conn = get_db()
        try:
            with conn:
                conn.execute(
                    "UPDATE books SET annotations_drive_id = ?, md_drive_id = COALESCE(NULLIF(?, ''), md_drive_id), last_synced_at = ?, annotations_dirty_at = '' WHERE id = ?",
                    (drive_json_id, md_drive_id, now_iso, book_id),
                )
        finally:
            conn.close()

        return {
            "status": "synced",
            "annotations_drive_id": drive_json_id,
            "json_filename": json_filename,
            "md_filename": md_filename,
            "synced_at": now_iso,
            "count": len(annotations),
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def export_notes_to_gdoc(book_id: str) -> dict:
    """Exports book highlights & notes as a Google Doc in Google Drive."""
    conn = get_db()
    try:
        book_row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book_row:
            raise RuntimeError("Book not found")
        ann_rows = conn.execute(
            "SELECT * FROM annotations WHERE book_id = ? AND COALESCE(deleted_at, '') = '' ORDER BY chapter_index ASC, created_at ASC",
            (book_id,),
        ).fetchall()
    finally:
        conn.close()

    book = dict(book_row)
    md_text = format_annotations_markdown(book, [dict(r) for r in ann_rows])
    doc_name = companion_filename_for(book["name"], " — Reading Notes")
    if has_drive_oauth():
        return drive_rest_upload_file(
            doc_name,
            md_text.encode("utf-8"),
            "text/markdown",
            parent_id=book.get("parent_folder_id") or "",
            target_mime="application/vnd.google-apps.document",
        )
    doc_name_md = doc_name + ".md"
    tmp_path = Path(tempfile.gettempdir()) / doc_name_md
    tmp_path.write_text(md_text, encoding="utf-8")

    cmd = ["mutate", "upload", str(tmp_path), "--mime-type", "application/vnd.google-apps.document", "--json"]
    if book.get("parent_folder_id"):
        cmd.extend(["--parent", book["parent_folder_id"]])

    proc = run_gdrive(cmd, timeout=45)
    try:
        tmp_path.unlink(missing_ok=True)
    except Exception:
        pass
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "Failed to upload Google Doc")
    return json.loads(proc.stdout)


def schedule_book_auto_sync(book_id: str, delay_seconds: float = 15.0):
    """Debounces background Drive & Zotero note sync shortly after any annotation create/update/delete."""
    def _run():
        with _AUTO_SYNC_LOCK:
            _AUTO_SYNC_TIMERS.pop(book_id, None)
        try:
            sync_annotations_to_drive(book_id)
        except Exception as exc:
            print(f"Auto-sync warning ({book_id}): {exc}", flush=True)
        try:
            from .zotero import is_zotero_auto_sync_enabled, sync_notes_to_zotero

            if is_zotero_auto_sync_enabled():
                conn = get_db()
                try:
                    row = conn.execute("SELECT zotero_key FROM books WHERE id = ?", (book_id,)).fetchone()
                    has_zkey = bool(row and (row["zotero_key"] or "").strip())
                finally:
                    conn.close()
                if has_zkey:
                    sync_notes_to_zotero(book_id)
        except Exception as exc:
            print(f"Zotero auto-sync warning ({book_id}): {exc}", flush=True)

    with _AUTO_SYNC_LOCK:
        prev = _AUTO_SYNC_TIMERS.get(book_id)
        if prev:
            prev.cancel()
        t = threading.Timer(delay_seconds, _run)
        t.daemon = True
        _AUTO_SYNC_TIMERS[book_id] = t
        t.start()


def sync_dirty_books_to_drive() -> int:
    conn = get_db()
    try:
        rows = conn.execute(
            """
            SELECT b.id FROM books b
            WHERE (b.annotations_dirty_at IS NOT NULL AND b.annotations_dirty_at != ''
                   AND (b.last_synced_at IS NULL OR b.last_synced_at = '' OR b.annotations_dirty_at > b.last_synced_at))
               OR EXISTS (
                SELECT 1 FROM annotations a
                WHERE a.book_id = b.id
                  AND (b.last_synced_at IS NULL OR b.last_synced_at = '' OR a.updated_at > b.last_synced_at)
            )
            """
        ).fetchall()
        book_ids = [r["id"] for r in rows]
    finally:
        conn.close()

    synced = 0
    for bid in book_ids:
        try:
            sync_annotations_to_drive(bid)
            synced += 1
        except Exception as exc:
            print(f"Periodic sync warning ({bid}): {exc}", flush=True)
    return synced


_PERIODIC_SYNC_LOCK = threading.Lock()
_PERIODIC_SYNC_STARTED = False


def start_periodic_drive_sync(interval_seconds: int = 900):
    global _PERIODIC_SYNC_STARTED
    with _PERIODIC_SYNC_LOCK:
        if _PERIODIC_SYNC_STARTED:
            return
        _PERIODIC_SYNC_STARTED = True
    def _loop():
        while True:
            time.sleep(interval_seconds)
            try:
                sync_dirty_books_to_drive()
            except Exception:
                pass

    t = threading.Thread(target=_loop, daemon=True, name="folio-periodic-drive-sync")
    t.start()


