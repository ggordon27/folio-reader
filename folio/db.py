"""SQLite database initialization, FTS5 full-text search, and settings helpers."""

from __future__ import annotations

import html as html_mod
import json
import os
import re
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, TypeVar

from .config import BASE_DIR, BOOKS_DIR, COVERS_DIR, DATA_DIR, DB_PATH, ensure_data_dirs, migrate_legacy_data_if_needed

_T = TypeVar("_T")

_PROGRESS_META_LOCK = threading.Lock()
_PROGRESS_META_CACHE: Dict[str, List[Tuple[str, int]]] = {}
_PROGRESS_META_MAX = 256


def chunked(seq: Sequence[_T], size: int = 450) -> Iterator[Sequence[_T]]:
    """Yields slices of at most `size` items so SQLite IN (...) stays safely under variable limits."""
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def invalidate_progress_meta_cache(book_id: Optional[str] = None):
    with _PROGRESS_META_LOCK:
        if book_id is None:
            _PROGRESS_META_CACHE.clear()
        else:
            _PROGRESS_META_CACHE.pop(book_id, None)


def get_progress_summary_for_book(
    conn: sqlite3.Connection, book_id: str, last_chapter_index: int, scroll_percent: float
) -> Tuple[int, int, str, int]:
    """
    Fast progress calculation backed by a slim in-memory cache of (chapter_title, word_count)
    so frequent scroll updates do not re-parse manifest_json on every request.
    """
    with _PROGRESS_META_LOCK:
        chapters_meta = _PROGRESS_META_CACHE.get(book_id)

    if chapters_meta is None:
        row = conn.execute("SELECT manifest_json FROM books WHERE id = ?", (book_id,)).fetchone()
        chapters_meta = []
        if row and row["manifest_json"]:
            try:
                manifest = json.loads(row["manifest_json"])
                chapters_meta = [
                    (c.get("title") or f"Sec. {i + 1}", int(c.get("word_count") or 0))
                    for i, c in enumerate((manifest or {}).get("chapters") or [])
                ]
            except Exception:
                chapters_meta = []
        with _PROGRESS_META_LOCK:
            if len(_PROGRESS_META_CACHE) >= _PROGRESS_META_MAX:
                _PROGRESS_META_CACHE.pop(next(iter(_PROGRESS_META_CACHE)))
            _PROGRESS_META_CACHE[book_id] = chapters_meta

    ch_count = len(chapters_meta)
    if ch_count == 0:
        return 0, 0, f"Sec. {max(0, last_chapter_index) + 1}", int(round(max(0.0, min(1.0, scroll_percent)) * 100))

    idx = max(0, min(ch_count - 1, int(last_chapter_index or 0)))
    ch_title = chapters_meta[idx][0] or f"Sec. {idx + 1}"
    total_words = sum(wc for _, wc in chapters_meta)
    sp = max(0.0, min(1.0, float(scroll_percent or 0.0)))

    if total_words > 0:
        words_before = sum(chapters_meta[i][1] for i in range(idx))
        cur_words = chapters_meta[idx][1]
        pct = min(100, int(round(((words_before + cur_words * sp) / total_words) * 100)))
    else:
        pct = min(100, int(round(((idx + sp) / ch_count) * 100)))
    return ch_count, total_words, ch_title, pct


def parse_pdf_page_number(page_number: str) -> int:
    """Extracts a 1-based integer PDF page from strings like 'p. 12' or '12'."""
    s = str(page_number or "").strip()
    m = re.match(r"^(?:p\.?\s*)?(\d+)$", s, re.IGNORECASE)
    return int(m.group(1)) if m else 0


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-16000")
    return conn


def compute_progress_summary(
    manifest: Optional[dict], last_chapter_index: int, scroll_percent: float
) -> Tuple[int, int, str, int]:
    """Returns (chapter_count, total_words, last_chapter_title, progress_percent)."""
    chapters = (manifest or {}).get("chapters") or []
    ch_count = len(chapters)
    if ch_count == 0:
        return 0, 0, f"Sec. {max(0, last_chapter_index) + 1}", int(round(max(0.0, min(1.0, scroll_percent)) * 100))

    idx = max(0, min(ch_count - 1, int(last_chapter_index or 0)))
    ch_title = chapters[idx].get("title") or f"Sec. {idx + 1}"
    total_words = sum(int(c.get("word_count") or 0) for c in chapters)
    sp = max(0.0, min(1.0, float(scroll_percent or 0.0)))

    if total_words > 0:
        words_before = sum(int(chapters[i].get("word_count") or 0) for i in range(idx))
        cur_words = int(chapters[idx].get("word_count") or 0)
        pct = min(100, int(round(((words_before + cur_words * sp) / total_words) * 100)))
    else:
        pct = min(100, int(round(((idx + sp) / ch_count) * 100)))
    return ch_count, total_words, ch_title, pct


def _reclaim_disk_space_if_needed(min_free_mb: int = 200):
    """
    Protects reader.db from SQLite 'disk I/O error' when a mounted volume fills up.
    Only removes 100% re-downloadable caches (covers/, then books/) — never touches reader.db.
    """
    try:
        usage = shutil.disk_usage(DATA_DIR)
        free_mb = usage.free / (1024 * 1024)
        total_mb = usage.total / (1024 * 1024)
        print(f"Folio volume disk usage: {free_mb:.1f} MB free / {total_mb:.1f} MB total", flush=True)
    except OSError:
        return

    if free_mb >= min_free_mb:
        return

    print(f"Low disk space ({free_mb:.1f} MB free < {min_free_mb} MB) — pruning regeneratable caches...", flush=True)
    # 1. Prune cover thumbnails first (100% regeneratable)
    if COVERS_DIR.is_dir():
        removed_covers = 0
        for p in COVERS_DIR.iterdir():
            if p.is_file():
                try:
                    p.unlink()
                    removed_covers += 1
                except OSError:
                    pass
        print(f"Pruned {removed_covers} cached cover thumbnails.", flush=True)

    # 2. If still low, prune cached book archives (100% re-downloadable from Drive)
    pruned_books = False
    try:
        free_mb = shutil.disk_usage(DATA_DIR).free / (1024 * 1024)
    except OSError:
        return pruned_books
    if free_mb < min_free_mb and BOOKS_DIR.is_dir():
        removed_books = 0
        for bdir in BOOKS_DIR.iterdir():
            if bdir.is_dir():
                shutil.rmtree(bdir, ignore_errors=True)
                removed_books += 1
        if removed_books:
            pruned_books = True
        print(f"Pruned {removed_books} cached book directories.", flush=True)
    return pruned_books


def init_db():
    ensure_data_dirs()
    migrate_legacy_data_if_needed()
    pruned_books = bool(_reclaim_disk_space_if_needed(min_free_mb=200))

    try:
        conn = get_db()
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError as exc:
        print(f"SQLite open/WAL warning ({exc}) — attempting WAL/SHM recovery...", flush=True)
        try:
            conn.close()
        except Exception:
            pass
        if _reclaim_disk_space_if_needed(min_free_mb=500):
            pruned_books = True
        shm_path = Path(f"{DB_PATH}-shm")
        if shm_path.exists():
            try:
                shm_path.unlink()
            except OSError:
                pass
        conn = get_db()
        conn.execute("PRAGMA journal_mode=WAL")
    try:
        with conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );

                CREATE TABLE IF NOT EXISTS books (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    title TEXT,
                    author TEXT,
                    publisher TEXT,
                    cover_href TEXT,
                    opf_dir TEXT,
                    parent_folder_id TEXT,
                    size INTEGER,
                    modified_time TEXT,
                    web_view_link TEXT,
                    downloaded INTEGER DEFAULT 0,
                    last_chapter_index INTEGER DEFAULT 0,
                    scroll_percent REAL DEFAULT 0.0,
                    last_opened_at TEXT,
                    annotations_drive_id TEXT,
                    last_synced_at TEXT,
                    manifest_json TEXT
                );

                CREATE TABLE IF NOT EXISTS annotations (
                    id TEXT PRIMARY KEY,
                    book_id TEXT NOT NULL,
                    chapter_index INTEGER NOT NULL,
                    chapter_href TEXT NOT NULL,
                    chapter_title TEXT,
                    selected_text TEXT NOT NULL,
                    note TEXT DEFAULT '',
                    gemini_response TEXT DEFAULT '',
                    color TEXT DEFAULT 'yellow',
                    occurrence_index INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chats (
                    id TEXT PRIMARY KEY,
                    book_id TEXT NOT NULL,
                    chapter_index INTEGER,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    selected_text TEXT DEFAULT '',
                    interaction_id TEXT DEFAULT '',
                    model TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bookmarks (
                    id TEXT PRIMARY KEY,
                    book_id TEXT NOT NULL,
                    chapter_index INTEGER NOT NULL,
                    chapter_title TEXT DEFAULT '',
                    scroll_percent REAL DEFAULT 0.0,
                    label TEXT DEFAULT '',
                    excerpt TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS argument_maps (
                    book_id TEXT NOT NULL,
                    chapter_index INTEGER NOT NULL,
                    map_json TEXT NOT NULL,
                    model TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (book_id, chapter_index)
                );

                CREATE TABLE IF NOT EXISTS hidden_books (
                    id TEXT PRIMARY KEY,
                    name TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    author TEXT DEFAULT '',
                    book_json TEXT DEFAULT '',
                    hidden_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS uncompiled_folders (
                    folder_id TEXT PRIMARY KEY,
                    folder_name TEXT NOT NULL,
                    folder_path TEXT DEFAULT '',
                    chapter_count INTEGER DEFAULT 0,
                    total_size INTEGER DEFAULT 0,
                    source_root TEXT DEFAULT '',
                    sample_files TEXT DEFAULT '[]',
                    updated_at TEXT NOT NULL
                );
                """
            )

            # Schema migrations for books & annotations
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(books)").fetchall()}
            if "folder_path" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN folder_path TEXT DEFAULT ''")
            if "tags" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN tags TEXT DEFAULT '[]'")
            if "meta_verified" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN meta_verified INTEGER DEFAULT 0")
            if "chapter_count" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN chapter_count INTEGER DEFAULT 0")
            if "total_words" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN total_words INTEGER DEFAULT 0")
            if "last_chapter_title" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN last_chapter_title TEXT DEFAULT ''")
            if "progress_percent" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN progress_percent INTEGER DEFAULT 0")
            if "has_cover" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN has_cover INTEGER DEFAULT 0")
            if "format" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN format TEXT DEFAULT 'epub'")
            if "pdf_category" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN pdf_category TEXT DEFAULT ''")
            if "page_count" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN page_count INTEGER DEFAULT 0")
            if "md_drive_id" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN md_drive_id TEXT DEFAULT ''")
            if "annotations_dirty_at" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN annotations_dirty_at TEXT DEFAULT ''")
            # Rich bibliographic & PDF pagination columns
            for col_name, col_def in (
                ("pub_year", "TEXT DEFAULT ''"),
                ("entry_type", "TEXT DEFAULT ''"),
                ("container_title", "TEXT DEFAULT ''"),
                ("volume", "TEXT DEFAULT ''"),
                ("issue", "TEXT DEFAULT ''"),
                ("pages", "TEXT DEFAULT ''"),
                ("place", "TEXT DEFAULT ''"),
                ("edition", "TEXT DEFAULT ''"),
                ("doi", "TEXT DEFAULT ''"),
                ("isbn", "TEXT DEFAULT ''"),
                ("page_offset", "INTEGER DEFAULT 0"),
                ("zotero_key", "TEXT DEFAULT ''"),
                ("zotero_tags", "TEXT DEFAULT '[]'"),
                ("zotero_note_key", "TEXT DEFAULT ''"),
                ("zotero_synced_at", "TEXT DEFAULT ''"),
                ("local_path", "TEXT DEFAULT ''"),
            ):
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE books ADD COLUMN {col_name} {col_def}")
            if pruned_books:
                conn.execute("UPDATE books SET downloaded = 0")

            ann_cols = {r["name"] for r in conn.execute("PRAGMA table_info(annotations)").fetchall()}
            if "page_number" not in ann_cols:
                conn.execute("ALTER TABLE annotations ADD COLUMN page_number TEXT DEFAULT ''")
            if "pdf_page" not in ann_cols:
                conn.execute("ALTER TABLE annotations ADD COLUMN pdf_page INTEGER DEFAULT 0")
            if "tags" not in ann_cols:
                conn.execute("ALTER TABLE annotations ADD COLUMN tags TEXT DEFAULT '[]'")
            if "deleted_at" not in ann_cols:
                conn.execute("ALTER TABLE annotations ADD COLUMN deleted_at TEXT DEFAULT ''")

            # Phase 4: Persistent Research Projects / Dossiers & Comparative Memos
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS project_books (
                    project_id TEXT NOT NULL,
                    book_id TEXT NOT NULL,
                    role TEXT DEFAULT 'source',
                    notes TEXT DEFAULT '',
                    added_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, book_id)
                );

                CREATE TABLE IF NOT EXISTS project_memos (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    memo_type TEXT DEFAULT 'comparison',
                    book_ids TEXT DEFAULT '[]',
                    content TEXT NOT NULL,
                    model TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

            # One-time backfill of pdf_page for existing PDF annotations so editing citation strings never hides highlights
            if not conn.execute("SELECT 1 FROM settings WHERE key = 'annotations_pdf_page_backfill_v1'").fetchone():
                pdf_ann_rows = conn.execute(
                    """
                    SELECT a.id, a.page_number
                    FROM annotations a
                    JOIN books b ON b.id = a.book_id
                    WHERE COALESCE(b.format, 'epub') = 'pdf'
                      AND COALESCE(a.pdf_page, 0) = 0
                      AND COALESCE(a.page_number, '') != ''
                    """
                ).fetchall()
                for ar in pdf_ann_rows:
                    pno = parse_pdf_page_number(ar["page_number"])
                    if pno > 0:
                        conn.execute("UPDATE annotations SET pdf_page = ? WHERE id = ?", (pno, ar["id"]))
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('annotations_pdf_page_backfill_v1', '1')")

            # One-time repair: queue PDFs with junk/typesetter titles (e.g. "Typeset.dvi") for metadata re-enrichment
            if not conn.execute("SELECT 1 FROM settings WHERE key = 'pdf_junk_title_repair_v1'").fetchone():
                from .pdf_reader import is_junk_pdf_title

                pdf_rows = conn.execute(
                    "SELECT id, COALESCE(title, '') AS title FROM books WHERE COALESCE(format, 'epub') = 'pdf'"
                ).fetchall()
                junk_ids = [r["id"] for r in pdf_rows if is_junk_pdf_title(r["title"])]
                if junk_ids:
                    conn.executemany("UPDATE books SET meta_verified = 0 WHERE id = ?", [(bid,) for bid in junk_ids])
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('pdf_junk_title_repair_v1', '1')")

            # One-time repair v2: immediately reset Brill/CIP boilerplate titles & authors (e.g. "lc record available at https...")
            # so deduplicate_books() stops collapsing distinct books, and queue them for clean CrossRef/title-page re-enrichment.
            if not conn.execute("SELECT 1 FROM settings WHERE key = 'pdf_junk_title_repair_v2'").fetchone():
                from .pdf_reader import clean_pdf_display_title, is_junk_pdf_author, is_junk_pdf_title

                pdf_rows = conn.execute(
                    "SELECT id, COALESCE(name, '') AS name, COALESCE(title, '') AS title, COALESCE(author, '') AS author FROM books WHERE COALESCE(format, 'epub') = 'pdf'"
                ).fetchall()
                repairs = []
                for r in pdf_rows:
                    bad_t = is_junk_pdf_title(r["title"])
                    bad_a = is_junk_pdf_author(r["author"])
                    if bad_t or bad_a:
                        clean_t, clean_a = clean_pdf_display_title(r["name"])
                        new_t = clean_t if bad_t else r["title"]
                        new_a = clean_a if bad_a else r["author"]
                        repairs.append((new_t, new_a, r["id"]))
                if repairs:
                    conn.executemany(
                        "UPDATE books SET title = ?, author = ?, meta_verified = 0 WHERE id = ?",
                        repairs,
                    )
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('pdf_junk_title_repair_v2', '1')")

            # Secondary indexes
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_annotations_book_ch ON annotations(book_id, chapter_index);
                CREATE INDEX IF NOT EXISTS idx_chats_book_created ON chats(book_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_bookmarks_book ON bookmarks(book_id);
                CREATE INDEX IF NOT EXISTS idx_books_opened ON books(last_opened_at DESC);
                CREATE INDEX IF NOT EXISTS idx_books_downloaded ON books(downloaded);
                CREATE INDEX IF NOT EXISTS idx_books_zotero_key ON books(zotero_key);
                """
            )

            # FTS5 virtual tables for instant full-text search
            conn.executescript(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS chapter_text_fts USING fts5(
                    book_id UNINDEXED,
                    chapter_index UNINDEXED,
                    chapter_title,
                    content,
                    tokenize='unicode61'
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS annotations_fts USING fts5(
                    ann_id UNINDEXED,
                    book_id UNINDEXED,
                    selected_text,
                    note,
                    gemini_response,
                    tokenize='unicode61'
                );
                """
            )

            # One-time backfill of precomputed progress summary columns from manifest_json
            if not conn.execute("SELECT 1 FROM settings WHERE key = 'progress_summary_backfill_v1'").fetchone():
                rows = conn.execute(
                    "SELECT id, manifest_json, last_chapter_index, scroll_percent FROM books WHERE manifest_json IS NOT NULL"
                ).fetchall()
                for r in rows:
                    try:
                        manifest = json.loads(r["manifest_json"])
                    except Exception:
                        manifest = None
                    ch_cnt, tot_words, ch_title, pct = compute_progress_summary(
                        manifest, r["last_chapter_index"] or 0, r["scroll_percent"] or 0.0
                    )
                    conn.execute(
                        "UPDATE books SET chapter_count = ?, total_words = ?, last_chapter_title = ?, progress_percent = ? WHERE id = ?",
                        (ch_cnt, tot_words, ch_title, pct, r["id"]),
                    )
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('progress_summary_backfill_v1', '1')")

            # One-time backfill of annotations_fts
            if not conn.execute("SELECT 1 FROM settings WHERE key = 'annotations_fts_backfill_v1'").fetchone():
                conn.execute("DELETE FROM annotations_fts")
                ann_rows = conn.execute(
                    "SELECT id, book_id, selected_text, note, gemini_response FROM annotations WHERE COALESCE(deleted_at, '') = ''"
                ).fetchall()
                conn.executemany(
                    "INSERT INTO annotations_fts (ann_id, book_id, selected_text, note, gemini_response) VALUES (?, ?, ?, ?, ?)",
                    [(r["id"], r["book_id"], r["selected_text"] or "", r["note"] or "", r["gemini_response"] or "") for r in ann_rows],
                )
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('annotations_fts_backfill_v1', '1')")

            # One-time backfill to decode HTML entities (e.g. &#8217;) in cached TOC/chapter titles
            if not conn.execute("SELECT 1 FROM settings WHERE key = 'html_unescape_toc_v1'").fetchone():
                def _unescape_str(val: Optional[str]) -> str:
                    if not val or "&" not in val:
                        return val or ""
                    return html_mod.unescape(val)

                book_rows = conn.execute(
                    "SELECT id, title, author, publisher, last_chapter_title, manifest_json FROM books WHERE manifest_json IS NOT NULL"
                ).fetchall()
                for r in book_rows:
                    try:
                        manifest = json.loads(r["manifest_json"])
                    except Exception:
                        continue
                    changed = False
                    for key in ("title", "author", "publisher"):
                        orig = manifest.get(key)
                        if isinstance(orig, str) and "&" in orig:
                            cleaned = _unescape_str(orig)
                            if cleaned != orig:
                                manifest[key] = cleaned
                                changed = True
                    for ch in manifest.get("chapters") or []:
                        orig = ch.get("title")
                        if isinstance(orig, str) and "&" in orig:
                            cleaned = _unescape_str(orig)
                            if cleaned != orig:
                                ch["title"] = cleaned
                                changed = True
                                conn.execute(
                                    "UPDATE chapter_text_fts SET chapter_title = ? WHERE book_id = ? AND chapter_index = ?",
                                    (cleaned, r["id"], ch.get("index")),
                                )
                    for entry in manifest.get("toc") or []:
                        orig = entry.get("label")
                        if isinstance(orig, str) and "&" in orig:
                            cleaned = _unescape_str(orig)
                            if cleaned != orig:
                                entry["label"] = cleaned
                                changed = True

                    new_title = _unescape_str(r["title"])
                    new_author = _unescape_str(r["author"])
                    new_pub = _unescape_str(r["publisher"])
                    new_last_ch = _unescape_str(r["last_chapter_title"])
                    if (
                        changed
                        or new_title != (r["title"] or "")
                        or new_author != (r["author"] or "")
                        or new_pub != (r["publisher"] or "")
                        or new_last_ch != (r["last_chapter_title"] or "")
                    ):
                        conn.execute(
                            """
                            UPDATE books
                            SET title = ?, author = ?, publisher = ?, last_chapter_title = ?, manifest_json = ?
                            WHERE id = ?
                            """,
                            (new_title, new_author, new_pub, new_last_ch, json.dumps(manifest), r["id"]),
                        )

                for tbl in ("annotations", "bookmarks"):
                    t_rows = conn.execute(
                        f"SELECT id, chapter_title FROM {tbl} WHERE chapter_title LIKE '%&%;%'"
                    ).fetchall()
                    for tr in t_rows:
                        cleaned = _unescape_str(tr["chapter_title"])
                        if cleaned != tr["chapter_title"]:
                            conn.execute(f"UPDATE {tbl} SET chapter_title = ? WHERE id = ?", (cleaned, tr["id"]))

                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('html_unescape_toc_v1', '1')")

            # Stamp-gated seed loading
            seed_file = BASE_DIR / "tag_seed.json"
            if seed_file.exists():
                try:
                    st = seed_file.stat()
                    stamp = f"{int(st.st_mtime)}:{st.st_size}"
                    prev_stamp = conn.execute("SELECT value FROM settings WHERE key = 'seed_tags_stamp'").fetchone()
                    if not prev_stamp or prev_stamp["value"] != stamp:
                        seed_map = json.loads(seed_file.read_text(encoding="utf-8"))
                        for bid, tags in seed_map.items():
                            if bid and tags:
                                conn.execute(
                                    "UPDATE books SET tags = ? WHERE id = ? AND (tags IS NULL OR tags = '' OR tags = '[]')",
                                    (json.dumps(tags), bid),
                                )
                        conn.execute(
                            "INSERT OR REPLACE INTO settings (key, value) VALUES ('seed_tags_stamp', ?)",
                            (stamp,),
                        )
                except Exception:
                    pass

            conn.execute(
                "DELETE FROM books WHERE LOWER(name) LIKE '%getting started with adobe digital editions%' OR LOWER(title) LIKE '%getting started with adobe digital editions%' OR id = '1Xx-8moh8UVB9Y_BVTNBkR2uLIbhIjvG0' OR LOWER(name) LIKE '%process-tracing methods%' OR parent_folder_id = '1nl6-80t4lZ7Yg8LDjaujJOiHOQ1NlbhX' OR LOWER(folder_path) LIKE '%_duplicates_to_trash%'"
            )

            meta_file = BASE_DIR / "metadata_seed.json"
            if meta_file.exists():
                try:
                    st = meta_file.stat()
                    stamp = f"{int(st.st_mtime)}:{st.st_size}"
                    prev_stamp = conn.execute("SELECT value FROM settings WHERE key = 'seed_meta_stamp'").fetchone()
                    if not prev_stamp or prev_stamp["value"] != stamp:
                        meta_map = json.loads(meta_file.read_text(encoding="utf-8"))
                        for bid, m in meta_map.items():
                            if not bid or not isinstance(m, dict):
                                continue
                            fp = m.get("folder_path", "")
                            if fp:
                                conn.execute(
                                    "UPDATE books SET folder_path = ? WHERE id = ? AND (folder_path IS NULL OR folder_path = '')",
                                    (fp, bid),
                                )
                        conn.execute(
                            "INSERT OR REPLACE INTO settings (key, value) VALUES ('seed_meta_stamp', ?)",
                            (stamp,),
                        )
                except Exception:
                    pass

            reverify_row = conn.execute("SELECT value FROM settings WHERE key = 'opf_reverify_v2'").fetchone()
            if not reverify_row:
                conn.execute("UPDATE books SET meta_verified = 0")
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('opf_reverify_v2', '1')")
    finally:
        conn.close()


def index_book_chapters_fts(book_id: str, chapter_texts: Iterable[Tuple[int, str, str]], conn: Optional[sqlite3.Connection] = None):
    """Replaces all FTS5 chapter text entries for a given book."""
    own_conn = conn is None
    if own_conn:
        conn = get_db()
    try:
        rows = [(book_id, idx, title or "", text or "") for idx, title, text in chapter_texts if text]
        if own_conn:
            with conn:
                conn.execute("DELETE FROM chapter_text_fts WHERE book_id = ?", (book_id,))
                if rows:
                    conn.executemany(
                        "INSERT INTO chapter_text_fts (book_id, chapter_index, chapter_title, content) VALUES (?, ?, ?, ?)",
                        rows,
                    )
        else:
            conn.execute("DELETE FROM chapter_text_fts WHERE book_id = ?", (book_id,))
            if rows:
                conn.executemany(
                    "INSERT INTO chapter_text_fts (book_id, chapter_index, chapter_title, content) VALUES (?, ?, ?, ?)",
                    rows,
                )
    finally:
        if own_conn:
            conn.close()


def upsert_annotation_fts(ann: dict, conn: Optional[sqlite3.Connection] = None):
    own_conn = conn is None
    if own_conn:
        conn = get_db()
    try:
        params = (
            ann["id"],
            ann["book_id"],
            ann.get("selected_text") or "",
            ann.get("note") or "",
            ann.get("gemini_response") or "",
        )
        if own_conn:
            with conn:
                conn.execute("DELETE FROM annotations_fts WHERE ann_id = ?", (ann["id"],))
                conn.execute(
                    "INSERT INTO annotations_fts (ann_id, book_id, selected_text, note, gemini_response) VALUES (?, ?, ?, ?, ?)",
                    params,
                )
        else:
            conn.execute("DELETE FROM annotations_fts WHERE ann_id = ?", (ann["id"],))
            conn.execute(
                "INSERT INTO annotations_fts (ann_id, book_id, selected_text, note, gemini_response) VALUES (?, ?, ?, ?, ?)",
                params,
            )
    finally:
        if own_conn:
            conn.close()


def delete_annotation_fts(ann_id: str, conn: Optional[sqlite3.Connection] = None):
    own_conn = conn is None
    if own_conn:
        conn = get_db()
    try:
        if own_conn:
            with conn:
                conn.execute("DELETE FROM annotations_fts WHERE ann_id = ?", (ann_id,))
        else:
            conn.execute("DELETE FROM annotations_fts WHERE ann_id = ?", (ann_id,))
    finally:
        if own_conn:
            conn.close()


def parse_concept_tags(raw) -> list:
    """Normalizes annotation concept tags into a deduplicated list of clean lowercase strings (without leading #)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                raw = json.loads(s)
            except Exception:
                raw = re.split(r"[,;\n]+", s)
        else:
            raw = re.split(r"[,;\n]+", s)
    if not isinstance(raw, (list, tuple, set)):
        return []
    out = []
    seen = set()
    for item in raw:
        t = re.sub(r"\s+", "-", str(item or "").strip().lstrip("#").lower())
        t = re.sub(r"[^a-z0-9_\-]", "", t).strip("-_")[:48]
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out[:20]


def build_fts_query(raw_query: str) -> str:
    """
    Converts a user search string into a safe FTS5 MATCH query.
    Preserves double-quoted "exact phrases" while prefix-matching bare terms.
    """
    q = (raw_query or "").strip()
    if not q:
        return ""
    clauses = []
    # Extract double-quoted exact phrases first
    def _take_phrase(match):
        words = re.findall(r"\w+", match.group(1), flags=re.UNICODE)
        if words:
            clauses.append('"' + " ".join(words[:10]) + '"')
        return " "

    remainder = re.sub(r'"([^"]+)"', _take_phrase, q)
    for tok in re.findall(r"\w+", remainder, flags=re.UNICODE)[:12]:
        clauses.append(f'"{tok}"*')
    return " ".join(clauses[:14])


def get_setting(key: str, default: str = "") -> str:
    conn = get_db()
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row and row["value"] is not None:
            return row["value"]
    finally:
        conn.close()
    return default


def set_setting(key: str, value: str):
    conn = get_db()
    try:
        with conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
    finally:
        conn.close()
    if key in ("folio_passcode", "folio_session_secret"):
        try:
            from .auth import invalidate_auth_cache
            invalidate_auth_cache()
        except Exception:
            pass


def resolve_gemini_api_key() -> str:
    db_key = get_setting("gemini_api_key", "").strip()
    if db_key:
        return db_key
    for env_var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(env_var, "").strip()
        if val:
            return val
    cfg_path = Path.home() / ".config" / "gemini-api" / "config.yaml"
    if cfg_path.exists():
        try:
            text = cfg_path.read_text(encoding="utf-8")
            m = re.search(r"api[_-]?key\s*:\s*['\"]?([A-Za-z0-9_\-]+)['\"]?", text)
            if m:
                return m.group(1)
        except Exception:
            pass
    return ""
