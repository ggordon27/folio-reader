"""Core automated test suite for Folio (run via `python -m unittest` or `pytest`)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import zipfile

# Configure an isolated temporary data directory before importing folio modules
_TEST_TMPDIR = tempfile.TemporaryDirectory(prefix="folio_test_")
os.environ["FOLIO_DATA_DIR"] = _TEST_TMPDIR.name

from unittest.mock import MagicMock, patch

import httpx
from fastapi.testclient import TestClient  # noqa: E402

from folio.app import app  # noqa: E402
from folio.db import build_fts_query, get_db, get_setting, init_db, parse_concept_tags  # noqa: E402
from folio.drive_sync import merge_remote_annotations_payload  # noqa: E402
from folio.epub import _sanitize_epub_html  # noqa: E402
from folio.export import (  # noqa: E402
    format_bibtex,
    format_chicago_citation,
    format_csl_json,
    make_citekey,
)
from folio.gemini import call_gemini_interactions_api  # noqa: E402
from folio.pdf_reader import classify_pdf_folder  # noqa: E402


class FolioCoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app)

    def setUp(self):
        conn = get_db()
        with conn:
            for tbl in ("annotations", "annotations_fts", "bookmarks", "books", "projects", "project_books", "project_memos", "settings"):
                conn.execute(f"DELETE FROM {tbl}")
            conn.execute(
                "INSERT INTO books (id, name, title, author, publisher, pub_year, format, tags, last_chapter_index, scroll_percent, last_opened_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("b_russ", "Russ - 2026 - Working Nature.epub", "Working Nature", "Daniela Russ", "Verso Books", "2026", "epub", '["Energy"]', 1, 0.2, "2026-12-10T10:00:00+00:00"),
            )
            conn.execute(
                "INSERT INTO books (id, name, title, author, publisher, pub_year, format) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("b_malm", "Malm - 2016 - Fossil Capital.epub", "Fossil Capital", "Andreas Malm", "Verso", "2016", "epub"),
            )
        conn.close()

    def test_schema_columns_present(self):
        conn = get_db()
        book_cols = {r["name"] for r in conn.execute("PRAGMA table_info(books)").fetchall()}
        ann_cols = {r["name"] for r in conn.execute("PRAGMA table_info(annotations)").fetchall()}
        conn.close()
        for col in ("md_drive_id", "annotations_dirty_at", "pub_year", "entry_type", "container_title", "doi", "isbn", "page_offset"):
            self.assertIn(col, book_cols)
        for col in ("tags", "deleted_at", "page_number", "pdf_page"):
            self.assertIn(col, ann_cols)

    def test_epub_html_sanitizer(self):
        dirty = '<p onclick="alert(1)">Hello <script>evil()</script><a href="javascript:alert(2)">link</a><iframe src="x"></iframe></p>'
        clean = _sanitize_epub_html(dirty)
        self.assertNotIn("<script", clean)
        self.assertNotIn("<iframe", clean)
        self.assertNotIn("onclick", clean)
        self.assertNotIn("javascript:", clean)
        self.assertIn("Hello", clean)

    def test_bibliographic_exports(self):
        old_book = {
            "id": "b1",
            "name": "Polanyi - The Great Transformation.epub",
            "title": "The Great Transformation: Political & Economic Origins",
            "author": "Karl Polanyi",
            "publisher": "Beacon Press",
            "place": "Boston",
            "modified_time": "2026-12-10T00:00:00Z",
        }
        self.assertEqual(make_citekey(old_book), "polanyindgreat")
        bib = format_bibtex(old_book)
        self.assertIn("@book{polanyindgreat,", bib)
        self.assertNotIn("year = {2026}", bib)
        self.assertIn("\\&", bib)

        art = {
            "id": "a1",
            "name": "russ-2024-energy.pdf",
            "title": "Does Energy Have History?",
            "author": "Daniela Russ",
            "pub_year": "2024",
            "entry_type": "article",
            "container_title": "History of Political Economy",
            "volume": "56",
            "issue": "2",
            "pages": "27-54",
            "doi": "10.1215/00182702-12345",
        }
        self.assertEqual(make_citekey(art), "russ2024does")
        self.assertIn("@article{russ2024does,", format_bibtex(art))
        csl = json.loads(format_csl_json(art))
        self.assertEqual(csl[0]["type"], "article-journal")
        self.assertEqual(csl[0]["issued"], {"date-parts": [[2024]]})
        chic = format_chicago_citation(art, page="p. 29")
        self.assertIn('Daniela Russ, "Does Energy Have History?," *History of Political Economy* 56, no. 2 (2024): 29', chic)

    def test_fts_phrase_query_and_concept_tags(self):
        self.assertEqual(build_fts_query('"epistemological crisis" energy'), '"epistemological crisis" "energy"*')
        self.assertEqual(parse_concept_tags(["#Epistemological Crisis", "energy", "ENERGY"]), ["epistemological-crisis", "energy"])

    def test_pdf_folder_classification_with_subfolders(self):
        mixed_pdfs = [
            {"id": "1", "name": "frontmatter.pdf", "size": 100000},
            {"id": "2", "name": "Russ - 2024 - Energy.pdf", "size": 2000000},
            {"id": "3", "name": "Malm - 2016 - Steam.pdf", "size": 2500000},
            {"id": "4", "name": "Mitchell - 2011 - Carbon.pdf", "size": 3000000},
        ]
        status, kept = classify_pdf_folder("f1", "Political Ecology", "Political Ecology", mixed_pdfs, set(), has_subfolders=True)
        self.assertEqual(status, "regular")
        self.assertEqual(len(kept), 3)

    def test_three_way_sync_merge_and_tombstones(self):
        conn = get_db()
        with conn:
            conn.execute(
                "INSERT INTO annotations (id, book_id, chapter_index, chapter_href, chapter_title, selected_text, note, color, tags, deleted_at, created_at, updated_at) "
                "VALUES (?, ?, 1, 'ch1.xhtml', 'Ch 1', 'Energy is historical.', 'Local newer note', 'blue', '[\"energy\"]', '', '2026-12-10T10:00:00Z', '2026-12-12T10:00:00Z')",
                ("ann_shared", "b_russ"),
            )
            conn.execute(
                "INSERT INTO annotations (id, book_id, chapter_index, chapter_href, chapter_title, selected_text, note, color, tags, deleted_at, created_at, updated_at) "
                "VALUES (?, ?, 1, 'ch1.xhtml', 'Ch 1', 'Will be deleted remotely.', '', 'yellow', '[]', '', '2026-12-10T10:00:00Z', '2026-12-10T12:00:00Z')",
                ("ann_del_remote", "b_russ"),
            )
        conn.close()

        stats = merge_remote_annotations_payload(
            "b_russ",
            {
                "schema_version": 2,
                "tags": ["Political Economy", "Energy"],
                "last_chapter_index": 4,
                "scroll_percent": 0.65,
                "last_opened_at": "2026-12-15T10:00:00+00:00",
                "synced_at": "2026-12-15T10:00:00+00:00",
                "reading_report": "# Restored Report",
                "annotations": [
                    {"id": "ann_shared", "selected_text": "Energy is historical.", "note": "Stale remote", "updated_at": "2026-12-11T10:00:00Z"},
                    {"id": "ann_remote_new", "selected_text": "From tablet.", "note": "Tablet note", "color": "green", "tags": ["mediation"], "updated_at": "2026-12-14T10:00:00Z"},
                ],
                "deleted_annotations": [{"id": "ann_del_remote", "deleted_at": "2026-12-13T10:00:00Z"}],
                "bookmarks": [{"id": "bm_1", "chapter_index": 3, "label": "Tablet bm", "scroll_percent": 0.5}],
            },
            comp_id="comp_1",
        )
        self.assertEqual(stats, {"merged": 1, "deleted": 1, "bookmarks_added": 1})
        self.assertEqual(get_setting("report_b_russ"), "# Restored Report")

    def test_api_metadata_concepts_projects_and_zip(self):
        r_meta = self.client.patch("/api/books/b_russ/metadata", json={"place": "London", "page_offset": -10})
        self.assertEqual(r_meta.status_code, 200)
        self.assertEqual(r_meta.json()["book"]["page_offset"], -10)

        r_csl = self.client.get("/api/books/b_russ/export.csl.json")
        self.assertEqual(r_csl.status_code, 200)
        self.assertEqual(r_csl.json()[0]["publisher-place"], "London")

        r_a1 = self.client.post("/api/books/b_russ/annotations", json={
            "selected_text": "The concept of energy was at the heart of the epistemological crisis.",
            "color": "blue",
            "page_number": "p. 29",
            "tags": ["energy", "epistemological-crisis"],
        })
        self.assertEqual(r_a1.status_code, 200)
        ann_id = r_a1.json()["annotation"]["id"]

        # Cross-book hijack must return 409
        r_hijack = self.client.post("/api/books/b_malm/annotations", json={"id": ann_id, "selected_text": "Hijack"})
        self.assertEqual(r_hijack.status_code, 409)

        # Concept ledger
        rc = self.client.get("/api/concepts/energy")
        self.assertEqual(rc.status_code, 200)
        self.assertEqual(rc.json()["count"], 1)

        # Project + Memo + ZIP
        rp = self.client.post("/api/projects", json={"name": "Energy Essay", "book_ids": ["b_russ", "b_malm"]})
        self.assertEqual(rp.status_code, 200)
        pid = rp.json()["project"]["id"]

        rm = self.client.post(f"/api/projects/{pid}/memos", json={
            "title": "Russ vs Malm",
            "content": "Comparison notes.",
            "book_ids": ["b_russ", "b_malm"],
        })
        self.assertEqual(rm.status_code, 200)

        rz = self.client.get(f"/api/projects/{pid}/export.zip")
        self.assertEqual(rz.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(rz.content), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("README.md", names)
            self.assertIn("references.bib", names)
            self.assertIn("references.csl.json", names)

    def test_gemini_non_stream_timeout_falls_back(self):
        fake_ok = MagicMock()
        fake_ok.status_code = 200
        fake_ok.json.return_value = {
            "id": "inter_2",
            "status": "completed",
            "output_text": "Fallback response",
        }
        fake_client = MagicMock()
        fake_client.post.side_effect = [
            httpx.ReadTimeout("The read operation timed out"),
            fake_ok,
        ]
        with patch("folio.gemini.resolve_gemini_api_key", return_value="test-key"), patch(
            "folio.gemini._get_gemini_client", return_value=fake_client
        ):
            res = call_gemini_interactions_api("Compare books", model="gemini-4-helium")
        self.assertEqual(res["output_text"], "Fallback response")
        self.assertEqual(res["model"], "gemini-4-hydrogen")
        self.assertEqual(fake_client.post.call_count, 2)

    def test_api_gemini_compare_stream(self):
        def _fake_stream(prompt, model="gemini-4-helium", **_kwargs):
            yield ("delta", "## 1. Core Theses\n")
            yield ("delta", "Both authors analyze energy.")
            yield (
                "done",
                {
                    "id": "inter_cmp",
                    "status": "completed",
                    "output_text": "## 1. Core Theses\nBoth authors analyze energy.",
                    "model": model,
                },
            )

        with patch("folio.app.stream_gemini_interactions_api", side_effect=_fake_stream):
            resp = self.client.post(
                "/api/gemini/compare/stream",
                json={"book_ids": ["b_russ", "b_malm"], "topic": "energy"},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.headers.get("content-type", ""))
        events = [
            json.loads(line[5:].strip())
            for line in resp.text.splitlines()
            if line.startswith("data:")
        ]
        self.assertEqual([e["type"] for e in events], ["delta", "delta", "done"])
        self.assertIn("Both authors analyze energy.", events[-1]["comparison"])

    def test_brill_online_cip_not_parsed_as_title_or_author(self):
        from folio.pdf_reader import (
            _extract_loc_cip_metadata,
            is_junk_pdf_author,
            is_junk_pdf_title,
        )

        brill_copyright_page = (
            "The Library of Congress Cataloging-in-Publication Data is available online at https://catalog.loc.gov\n"
            "lc record available at https://lccn.loc.gov/2024047049\n"
            "Typeface for the Latin, Greek, and Cyrillic scripts: “Brill”. See and download: brill.com/brill-typeface.\n"
            "issn 1570-1522\n"
            "isbn 978-90-04-71381-9 (hardback)\n"
            "doi 10.1163/9789004713826\n"
            "Copyright 2025 by Andrés Saenz de Sicilia. Published by Koninklijke Brill bv, Leiden, The Netherlands.\n"
        )
        title, author, publisher, pub_year, isbn, _ = _extract_loc_cip_metadata([brill_copyright_page])
        self.assertEqual(title, "")
        self.assertEqual(author, "")
        self.assertEqual(publisher, "Brill")
        self.assertEqual(pub_year, "2025")
        self.assertEqual(isbn, "9789004713819")

        self.assertTrue(
            is_junk_pdf_title(
                'lc record available at https: //lccn.loc.gov/2024047049 Typeface for the Latin, Greek, and Cyrillic scripts: “Brill”. See and download: brill.com'
            )
        )
        self.assertTrue(is_junk_pdf_author("brill\u2011typeface. issn 1570-1522"))
        self.assertFalse(is_junk_pdf_title("Subsumption in Kant, Hegel and Marx"))
        self.assertFalse(is_junk_pdf_author("Andrés Saenz de Sicilia"))

    def test_zotero_schema_and_note_html(self):
        from folio.db import set_setting
        from folio.zotero import format_zotero_note_html

        conn = get_db()
        book_cols = {r["name"] for r in conn.execute("PRAGMA table_info(books)").fetchall()}
        conn.close()
        for col in ("zotero_key", "zotero_tags", "zotero_note_key", "zotero_synced_at", "local_path"):
            self.assertIn(col, book_cols)

        set_setting("report_b_russ", "## Synthesis\n- Energy is **socially constituted**.")
        book = {
            "id": "b_russ",
            "name": "Russ - 2026 - Working Nature.epub",
            "title": "Working Nature",
            "author": "Daniela Russ",
            "publisher": "Verso Books",
            "pub_year": "2026",
        }
        anns = [
            {
                "color": "blue",
                "chapter_title": "Introduction",
                "page_number": "p. 14",
                "selected_text": "Energy became a universal measure of work.",
                "note": "Key thesis statement",
                "gemini_response": "",
                "tags": '["energy-history"]',
            }
        ]
        html = format_zotero_note_html(book, anns, folio_base_url="https://folio.example.com")
        self.assertIn('data-folio-book-id="b_russ"', html)
        self.assertIn("Folio ID: b_russ", html)
        self.assertIn("Synthesized Reading Report", html)
        self.assertIn("<strong>socially constituted</strong>", html)
        self.assertIn("[BLUE] Critical Points (1)", html)
        self.assertIn("#energy-history", html)
        self.assertIn("https://folio.example.com/?book=b_russ", html)

    def test_zotero_api_sync_open_and_push_note(self):
        from folio.db import set_setting

        set_setting("zotero_api_key", "test_zot_key_12345")
        set_setting("zotero_user_id", "2914940")

        fake_zotero_items = [
            {
                "key": "ZOTRUSS1",
                "version": 120,
                "data": {
                    "itemType": "book",
                    "title": "Working Nature",
                    "creators": [{"creatorType": "author", "firstName": "Daniela", "lastName": "Russ"}],
                    "date": "2026",
                    "publisher": "Verso Books",
                    "tags": [{"tag": "energy-history"}, {"tag": "political-economy"}],
                },
            }
        ]

        # 1. Sync Zotero tags into Folio
        with patch("folio.zotero._fetch_zotero_items_paginated", return_value=(fake_zotero_items, "120")):
            sync_resp = self.client.post("/api/zotero/sync")
        self.assertEqual(sync_resp.status_code, 200)
        sdata = sync_resp.json()
        self.assertTrue(sdata["ok"])
        self.assertEqual(sdata["matched_books"], 1)
        self.assertEqual(sdata["newly_linked"], 1)

        # Verify zotero_key and zotero_tags show up in /api/books
        books_resp = self.client.get("/api/books")
        russ_book = next(b for b in books_resp.json()["books"] if b["id"] == "b_russ")
        self.assertEqual(russ_book["zotero_key"], "ZOTRUSS1")
        self.assertEqual(russ_book["zotero_tags"], ["energy-history", "political-economy"])

        # 2. Open item from Zotero deep link (?zotero_key=ZOTRUSS1)
        open_resp = self.client.post("/api/zotero/open/ZOTRUSS1")
        self.assertEqual(open_resp.status_code, 200)
        odata = open_resp.json()
        self.assertEqual(odata["book_id"], "b_russ")
        self.assertTrue(odata["matched"])

        # 3. Push living reading note to Zotero via Web API
        with patch("folio.zotero._upsert_note_via_web_api", return_value=("NOTEKEY9", "created")) as mock_upsert:
            push_resp = self.client.post("/api/books/b_russ/sync-zotero")
        self.assertEqual(push_resp.status_code, 200)
        pdata = push_resp.json()
        self.assertTrue(pdata["ok"])
        self.assertEqual(pdata["note_key"], "NOTEKEY9")
        self.assertEqual(pdata["action"], "created")
        self.assertEqual(pdata["transport"], "web_api")
        mock_upsert.assert_called_once()


if __name__ == "__main__":
    unittest.main()
