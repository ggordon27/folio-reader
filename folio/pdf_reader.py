"""PDF parsing (PyMuPDF), folder-level chapter filtering, and BookTool compilation integration."""

from __future__ import annotations

import json
import os
import re
import statistics
import sys
import threading
import urllib.parse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import fitz  # PyMuPDF
import httpx

from .config import (
    BOOKS_DIR,
    BOOKTOOL_DIR,
    CAMBRIDGE_CORE_BOOKS_FOLDER_ID,
    CAMBRIDGE_CORE_ELEMENTS_FOLDER_ID,
    CAMBRIDGE_CORE_JOURNALS_FOLDER_ID,
)

fitz.TOOLS.mupdf_display_errors(False)

# Filename patterns for chapter/frontmatter/backmatter PDFs
_FRONT_TOC_RE = re.compile(
    r"(?:^|[\s_\-.])(?:contents|table[\s_]+of[\s_]+contents|frontmatter|front[\s_]+matter|front|title[\s_]+page|copyright|half[\s_]+title)\s*\.pdf$",
    re.IGNORECASE,
)
_BACKMATTER_RE = re.compile(
    r"(?:^|[\s_\-.])(?:index|bibliography|biblio|references|notes|endnotes|acknowledg(?:e)?ments|preface|contributors|list[\s_]+of[\s_]+(?:figures|tables|illustrations)|about[\s_]+the[\s_]+author|backmatter|back[\s_]+matter|colophon|appendix)\s*\.pdf$",
    re.IGNORECASE,
)
_DEGRUYTER_BRILL_RE = re.compile(
    r"^\d+(?:\.\d+)?_pp_[ivxlcdm0-9]+_[ivxlcdm0-9]+_.*\.pdf$",
    re.IGNORECASE,
)
_CHAPTER_NUM_RE = re.compile(
    r"(?:^|[\s_\-.])(?:ch(?:ap(?:ter)?)?\.?\s*\d+|part[\s_]+[ivx\d]+|intro(?:duction)?|conclusion|epilogue|prologue)\s*(?:[\s_\-.]|\.(?=pdf$))",
    re.IGNORECASE,
)
_COMPLETE_BOOK_RE = re.compile(
    r"(?:-\s*complete|_compiled|\bcomplete\s+book|\bfull\s+book)\s*\.pdf$",
    re.IGNORECASE,
)
_ARTICLE_NAME_RE = re.compile(
    r"(?:^[a-z]+-(?:[a-z]+-|et-al-)?(?:19|20)\d{2}-| - (?:19|20)\d{2} - |^\d{4}\s+-\s+|journal|review|quarterly)",
    re.IGNORECASE,
)
_NUMBERED_PREFIX_RE = re.compile(
    r"^(?:\d{1,2}|[ivxlcdm]+)[\s._-]",
    re.IGNORECASE,
)


def _norm_stem(name: str) -> str:
    s = re.sub(r"\.pdf$", "", (name or "").lower())
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def is_chapter_like_filename(name: str) -> bool:
    """Returns True if an individual PDF filename looks like a book chapter or front/backmatter."""
    n = (name or "").strip()
    if not n.lower().endswith(".pdf"):
        return False
    if _COMPLETE_BOOK_RE.search(n) or " -- " in n:
        return False
    return bool(
        _FRONT_TOC_RE.search(n)
        or _BACKMATTER_RE.search(n)
        or _DEGRUYTER_BRILL_RE.match(n)
        or _CHAPTER_NUM_RE.search(n)
    )


def _pick_full_book_candidate(folder_name: str, pdfs: List[dict]) -> Optional[dict]:
    """
    Given a list of PDF dicts in a book subfolder, returns the full-book PDF if one exists,
    otherwise None.
    """
    if not pdfs:
        return None

    # 1. Explicit "- Complete.pdf" / "_compiled.pdf"
    complete_hits = [f for f in pdfs if _COMPLETE_BOOK_RE.search(f.get("name") or "")]
    if complete_hits:
        return max(complete_hits, key=lambda f: int(f.get("size") or 0))

    # 2. User's "author -- book title.pdf" convention
    dash_hits = [f for f in pdfs if " -- " in (f.get("name") or "")]
    if dash_hits:
        return max(dash_hits, key=lambda f: int(f.get("size") or 0))

    # 3. Filename matches folder name (e.g. BookTool output "<Folder Name>.pdf")
    #    Must NOT be a tiny front/intro file (e.g. "After Marx.pdf" 84 KB among 120 KB chapters).
    norm_folder = _norm_stem(folder_name)
    sizes = [int(f.get("size") or 0) for f in pdfs if int(f.get("size") or 0) > 0]
    median_size = statistics.median(sizes) if sizes else 0

    for f in sorted(pdfs, key=lambda x: int(x.get("size") or 0), reverse=True):
        fname = f.get("name") or ""
        if is_chapter_like_filename(fname):
            continue
        fsize = int(f.get("size") or 0)
        fstem = _norm_stem(fname)
        name_matches = bool(
            norm_folder
            and (
                fstem == norm_folder
                or fstem == f"{norm_folder} compiled"
                or (len(norm_folder) >= 8 and fstem.startswith(norm_folder))
            )
        )
        if name_matches and (len(pdfs) == 1 or (fsize >= 400_000 and fsize >= median_size * 2.2)):
            return f

    return None


def classify_pdf_folder(
    folder_id: str,
    folder_name: str,
    folder_path: str,
    pdfs: List[dict],
    ancestor_ids: set,
    has_subfolders: bool = False,
) -> Tuple[str, List[dict]]:
    """
    Classifies a Drive folder's PDFs.
    Returns (status, kept_pdfs) where status is one of:
      - 'cambridge_book_complete'
      - 'cambridge_book_uncompiled'
      - 'cambridge_element'
      - 'cambridge_journal'
      - 'chapter_book_complete'
      - 'chapter_book_uncompiled'
      - 'regular'
    Each kept PDF dict has 'pdf_category' set ('book' | 'element' | 'article').
    """
    if not pdfs:
        return "regular", []

    # 1. Cambridge Core / Elements
    if folder_id == CAMBRIDGE_CORE_ELEMENTS_FOLDER_ID or CAMBRIDGE_CORE_ELEMENTS_FOLDER_ID in ancestor_ids:
        out = []
        for f in pdfs:
            if not _FRONT_TOC_RE.search(f.get("name") or ""):
                f["pdf_category"] = "element"
                out.append(f)
        return "cambridge_element", out

    # 2. Cambridge Core / Journals
    if folder_id == CAMBRIDGE_CORE_JOURNALS_FOLDER_ID or CAMBRIDGE_CORE_JOURNALS_FOLDER_ID in ancestor_ids:
        out = []
        for f in pdfs:
            f["pdf_category"] = "article"
            out.append(f)
        return "cambridge_journal", out

    # 3. Cambridge Core / Books / <Book Subfolder>
    if CAMBRIDGE_CORE_BOOKS_FOLDER_ID in ancestor_ids and folder_id != CAMBRIDGE_CORE_BOOKS_FOLDER_ID:
        full_book = _pick_full_book_candidate(folder_name, pdfs)
        if full_book:
            full_book["pdf_category"] = "book"
            return "cambridge_book_complete", [full_book]
        return "cambridge_book_uncompiled", []

    # 4. General / nerd stuff folder: detect whether this folder is a chapter-split book
    total = len(pdfs)
    front_toc_count = sum(1 for f in pdfs if _FRONT_TOC_RE.search(f.get("name") or ""))
    degruyter_count = sum(1 for f in pdfs if _DEGRUYTER_BRILL_RE.match(f.get("name") or ""))
    chapter_num_count = sum(1 for f in pdfs if _CHAPTER_NUM_RE.search(f.get("name") or ""))
    backmatter_count = sum(1 for f in pdfs if _BACKMATTER_RE.search(f.get("name") or ""))
    chapter_like_count = sum(1 for f in pdfs if is_chapter_like_filename(f.get("name") or ""))
    numbered_prefix_count = sum(1 for f in pdfs if _NUMBERED_PREFIX_RE.match(f.get("name") or ""))

    chapter_ratio = chapter_like_count / total
    numbered_ratio = numbered_prefix_count / total
    degruyter_ratio = degruyter_count / total

    # Topic folders with subdirectories are almost never single chapter-split books unless
    # an overwhelming majority of their own PDFs are chapter files.
    if has_subfolders:
        is_chapter_folder = total >= 3 and (
            chapter_ratio >= 0.65
            or (degruyter_count >= 2 and degruyter_ratio >= 0.5)
        )
    else:
        is_chapter_folder = total >= 3 and (
            (degruyter_count >= 2 and degruyter_ratio >= 0.4)
            or (
                chapter_like_count >= 3
                and chapter_ratio >= 0.25
                and (front_toc_count >= 1 or chapter_num_count >= 2 or backmatter_count >= 2)
            )
            or (front_toc_count >= 1 and (chapter_ratio >= 0.20 or numbered_ratio >= 0.5))
            or (chapter_num_count >= 2 and numbered_ratio >= 0.5)
        )

    if is_chapter_folder:
        full_book = _pick_full_book_candidate(folder_name, pdfs)
        if full_book:
            full_book["pdf_category"] = "book"
            return "chapter_book_complete", [full_book]
        return "chapter_book_uncompiled", []

    # 5. Regular folder (books + journal articles + essays)
    out = []
    for f in pdfs:
        fname = f.get("name") or ""
        # Skip stray loose frontmatter/contents/De Gruyter single-section files
        if _FRONT_TOC_RE.search(fname) or _DEGRUYTER_BRILL_RE.match(fname):
            continue
        fsize = int(f.get("size") or 0)
        if _ARTICLE_NAME_RE.search(fname) or (fsize > 0 and fsize < 750_000 and " -- " not in fname):
            f["pdf_category"] = "article"
        else:
            f["pdf_category"] = "book"
        out.append(f)
    return "regular", out


def clean_pdf_display_title(filename: str, folder_name: str = "") -> Tuple[str, str]:
    """
    Extracts a clean (title, author) from common PDF naming patterns:
    - "Author -- Book Title.pdf"
    - "Book Title - Complete.pdf"
    - "History and Theory - 2026 - Author - Title.pdf"
    """
    stem = re.sub(r"\.pdf$", "", (filename or "").strip(), flags=re.IGNORECASE)
    stem = re.sub(r"\s*-\s*complete$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"_compiled$", "", stem, flags=re.IGNORECASE)

    if " -- " in stem:
        parts = stem.split(" -- ", 1)
        author = parts[0].strip()
        title = parts[1].strip()
        return title or stem, author

    # Academic article pattern: "Journal - 2026 - Author - Title"
    m_art = re.match(r"^.+?\s-\s(?:19|20)\d{2}\s-\s([^-]+?)\s-\s(.+)$", stem)
    if m_art:
        return m_art.group(2).strip(), m_art.group(1).strip()

    clean = stem.replace("_", " ").strip()
    # Title-case only if entirely lowercase
    if clean == clean.lower():
        clean = " ".join(w[:1].upper() + w[1:] for w in clean.split())
    return clean or folder_name or filename, ""


_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)")
_JUNK_PDF_TITLE_RE = re.compile(
    r"^(?:microsoft\s+word|untitled|adobe|cambridge\s+core|project\s+muse|jstor|doi:|http|p\d+|ch\d+|full\s+text|index|typeset\b|quarkxpress|indesign|framemaker|acrobat|dvips|latex\b)",
    re.IGNORECASE,
)
_JUNK_PDF_TITLE_CONTENT_RE = re.compile(
    r"(?:https?://|www\.|lccn\.loc\.gov|catalog\.loc\.gov|lc\s+record\s+available|cataloging-in-publication|typeface\s+for\s+the\s+latin|all\s+rights\s+reserved|editorial\s+board|\bissn\s+\d{4}[-\u2010-\u2015]\d{3}[\dxX]|\bisbn\s+97[89])",
    re.IGNORECASE,
)
_JUNK_PDF_AUTHOR_RE = re.compile(
    r"(?:https?://|www\.|brill[-\u2010-\u2015]?typeface|typeface|\bissn\b|\bisbn\b|\bdoi\b|editorial\s+board|catalog\.loc\.gov|lccn\.loc\.gov)",
    re.IGNORECASE,
)
_JUNK_FILE_EXT_RE = re.compile(
    r"\.(?:pdf|dvi|ps|eps|tex|doc|docx|indd|qxd|qxp|fm|rtf|txt|html?|xml|pm6|p65|ai|pages|odt)$",
    re.IGNORECASE,
)
_COVER_SHEET_RE = re.compile(
    r"(?:project\s+muse|downloaded\s+from\s+https?://|jstor\.org|cambridge\.org/core|terms\s+of\s+use|access\s+provided\s+by)",
    re.IGNORECASE,
)


def _is_usable_title(t: str) -> bool:
    s = _clean_line(t)
    if len(s) < 3 or len(s) > 260:
        return False
    if _JUNK_FILE_EXT_RE.search(s) or _JUNK_PDF_TITLE_RE.match(s) or _JUNK_PDF_TITLE_CONTENT_RE.search(s):
        return False
    return True


def is_junk_pdf_title(t: str) -> bool:
    """Returns True if a stored PDF title looks like an auto-generated junk/typesetter/boilerplate string."""
    s = _clean_line(t)
    if not s:
        return True
    return not _is_usable_title(s)


def is_junk_pdf_author(a: str) -> bool:
    """Returns True if a stored PDF author looks like boilerplate, a URL, or an ISSN/typeface notice."""
    s = _clean_line(a)
    if not s:
        return False
    return bool(_JUNK_PDF_AUTHOR_RE.search(s))


_CROSSREF_LOCK = threading.Lock()
_CROSSREF_CLIENT: Optional[httpx.Client] = None


def _get_crossref_client() -> httpx.Client:
    global _CROSSREF_CLIENT
    with _CROSSREF_LOCK:
        if _CROSSREF_CLIENT is None or _CROSSREF_CLIENT.is_closed:
            _CROSSREF_CLIENT = httpx.Client(
                timeout=8.0,
                headers={"User-Agent": "FolioReader/1.0 (mailto:folio@local)"},
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            )
        return _CROSSREF_CLIENT


def _map_crossref_type(cr_type: str) -> str:
    t = (cr_type or "").lower()
    if t in ("journal-article", "proceedings-article"):
        return "article"
    if t in ("book-chapter", "book-section", "book-part"):
        return "incollection"
    return "book"


def lookup_crossref_doi(doi: str) -> dict:
    """Queries CrossRef REST API for rich bibliographic metadata from a DOI."""
    clean_doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (doi or "").strip(), flags=re.IGNORECASE)
    clean_doi = clean_doi.rstrip(".,;:) ]")
    if not clean_doi:
        return {}
    url = f"https://api.crossref.org/works/{urllib.parse.quote(clean_doi, safe='')}"
    try:
        resp = _get_crossref_client().get(url)
        if resp.status_code != 200:
            return {}
        msg = (resp.json() or {}).get("message") or {}
    except Exception:
        return {}

    titles = msg.get("title") or []
    subtitles = msg.get("subtitle") or []
    main_t = _clean_line(titles[0]) if titles else ""
    sub_t = _clean_line(subtitles[0]) if subtitles else ""
    full_title = (
        f"{main_t}: {sub_t}"
        if (main_t and sub_t and sub_t.lower() not in main_t.lower())
        else main_t
    )

    authors: List[str] = []
    for a in (msg.get("author") or msg.get("editor") or [])[:8]:
        given = (a.get("given") or "").strip()
        family = (a.get("family") or "").strip()
        full = f"{given} {family}".strip() if (given or family) else (a.get("name") or "").strip()
        if full:
            authors.append(full)
    author_str = ", ".join(authors)

    container_list = msg.get("container-title") or []
    container_title = _clean_line(container_list[0]) if container_list else ""
    publisher = _clean_line(msg.get("publisher") or "")
    pub_year = ""
    for date_key in ("published-print", "published-online", "issued", "created"):
        parts = ((msg.get(date_key) or {}).get("date-parts") or [[]])[0]
        if parts and str(parts[0]).isdigit():
            pub_year = str(parts[0])
            break
    isbn_list = msg.get("ISBN") or []
    isbn = re.sub(r"[^0-9Xx]", "", str(isbn_list[0])) if isbn_list else ""
    return {
        "title": full_title,
        "author": author_str,
        "publisher": publisher,
        "pub_year": pub_year,
        "entry_type": _map_crossref_type(msg.get("type") or ""),
        "container_title": container_title,
        "volume": str(msg.get("volume") or "").strip(),
        "issue": str(msg.get("issue") or "").strip(),
        "pages": str(msg.get("page") or "").strip(),
        "place": _clean_line(msg.get("publisher-location") or ""),
        "doi": clean_doi,
        "isbn": isbn,
    }


def _lookup_crossref_doi(doi: str) -> Tuple[str, str, str]:
    """Backwards-compatible (title, author, publisher) CrossRef helper."""
    info = lookup_crossref_doi(doi)
    return info.get("title", ""), info.get("author", ""), info.get("publisher") or info.get("container_title", "")


def _extract_loc_cip_metadata(front_texts: List[str]) -> Tuple[str, str, str, str, str, str]:
    """Extracts (title, author, publisher, pub_year, isbn, place) from Library of Congress CIP / copyright page."""
    title = ""
    author = ""
    publisher = ""
    pub_year = ""
    isbn = ""
    place = ""
    for txt in front_texts:
        flat = _clean_line(txt)
        # 1. Modern RDA CIP: "Title: Staple security : bread and wheat in Egypt / Jessica Barnes."
        m_loc = re.search(
            r"Title:\s*(.+?)\.\s+(?:Other\s+titles|Description|Identifiers|Subjects|Classification|LC\s+record):",
            flat,
        )
        if not m_loc:
            m_loc = re.search(r"Title:\s*([^/]+/\s*[^.]{2,120})\.", flat)
        if m_loc and "/" in m_loc.group(1):
            t_part, a_part = m_loc.group(1).rsplit("/", 1)
            t_part = re.sub(r"\s*:\s*", ": ", t_part.strip())
            a_part = re.sub(r"^(?:by|edited\s+by)\s+", "", a_part.strip(), flags=re.IGNORECASE).strip(" ,.;")
            if _is_usable_title(t_part):
                title = _format_toc_title(t_part) if t_part.isupper() else t_part
            if a_part and len(a_part) <= 120 and not is_junk_pdf_author(a_part):
                author = a_part

        # 2. Classic pre-RDA CIP:
        #    Library of Congress Cataloging-in-Publication Data
        #    Thomas, Peter D.
        #    The Gramscian moment : philosophy, hegemony, and Marxism / by Peter D. Thomas.
        #    p. cm. – ...
        if not title and re.search(r"Cataloging-in-Publication\s+Data", txt, re.IGNORECASE):
            raw_lines = [_clean_line(l) for l in txt.splitlines() if l.strip()]
            cip_idx = next(
                (i for i, l in enumerate(raw_lines) if re.search(r"Cataloging-in-Publication\s+Data", l, re.IGNORECASE)),
                -1,
            )
            # Skip online-only pointers like "The Library of Congress Cataloging-in-Publication Data is available online at https://catalog.loc.gov"
            if cip_idx >= 0 and not re.search(r"(?:available\s+online|available\s+at\s+https?://|catalog\.loc\.gov)", raw_lines[cip_idx], re.IGNORECASE):
                cip_body: List[str] = []
                for l in raw_lines[cip_idx + 1 : cip_idx + 10]:
                    if re.match(
                        r"^(?:p\.\s*cm\.|pages\s+cm|Includes\s+bibliographical|ISBN\b|ISSN\b|DOI\b|LC\s+record\b|Typeface\b|Copyright\b|©|Printed\s+in\b|1\.\s)",
                        l,
                        re.IGNORECASE,
                    ) or re.search(r"(?:https?://|catalog\.loc\.gov|lccn\.loc\.gov)", l, re.IGNORECASE):
                        break
                    cip_body.append(l)
                if cip_body:
                    # First line is often "Last, First M., 1973-"
                    start_t_idx = 0
                    m_auth_line = re.match(
                        r"^([A-Z][A-Za-z'\-\s]+),\s*([A-Z][A-Za-z'\-.\s]+?)(?:,\s*(?:18|19|20)\d{2}[-–]?\d*|\.)?$",
                        cip_body[0],
                    )
                    if m_auth_line and "/" not in cip_body[0] and len(cip_body) >= 2:
                        if not author:
                            author = _clean_line(f"{m_auth_line.group(2)} {m_auth_line.group(1)}").strip(" ,.;")
                        start_t_idx = 1
                    title_blob = _clean_line(" ".join(cip_body[start_t_idx:]))
                    if "/" in title_blob and not re.search(r"(?:https?://|\.[a-z]{2,4}/)", title_blob, re.IGNORECASE):
                        t_part, a_part = title_blob.rsplit("/", 1)
                        t_part = re.sub(r"\s*:\s*", ": ", t_part.strip()).rstrip(" .")
                        a_part = re.sub(r"^(?:by|edited\s+by)\s+", "", a_part.strip(), flags=re.IGNORECASE).strip(" ,.;")
                        if _is_usable_title(t_part):
                            title = _format_toc_title(t_part) if t_part.isupper() else t_part
                        if a_part and len(a_part) <= 120 and not is_junk_pdf_author(a_part):
                            author = a_part
                    elif _is_usable_title(title_blob.rstrip(" .")):
                        t_part = re.sub(r"\s*:\s*", ": ", title_blob.rstrip(" ."))
                        title = _format_toc_title(t_part) if t_part.isupper() else t_part

        if not author:
            m_names = re.search(r"Names:\s*([A-Z][^,.;]+,\s*[A-Z][^,.;]+?)(?:,\s*(?:19|20)\d{2}|,\s*author|,\s*editor|\.)", flat)
            if m_names:
                parts = [p.strip() for p in m_names.group(1).split(",", 1)]
                if len(parts) == 2 and parts[1]:
                    author = f"{parts[1]} {parts[0]}".strip()

        if not publisher:
            m_pub = re.search(
                r"(?:Published\s+by|(?:Copyright\s+)?(?:©\s*)?(?:19|20)\d{2}\s+(?:by\s+)?)\s*([A-Z][A-Za-z0-9&'\s\-]{2,70}?(?:Press|Books|Publishing|Publishers|Routledge|Verso|Palgrave|Springer|Brill(?:\s+NV)?|De\s+Gruyter|Sage|Wiley|Polity|Pluto|Haymarket|Zed))",
                flat,
            )
            if m_pub:
                publisher = _clean_line(m_pub.group(1))
                # Normalize "Koninklijke Brill NV" -> "Brill"
                if re.search(r"\bKoninklijke\s+Brill\b", publisher, re.IGNORECASE):
                    publisher = "Brill"
                # Check for city immediately following publisher (e.g. ", Leiden, The Netherlands")
                if not place:
                    after = flat[m_pub.end() : m_pub.end() + 50]
                    m_pl = re.match(r"^\s*,\s*([A-Z][A-Za-z\s\-]{2,30}?)(?:,|\.|;|\s*$)", after)
                    if m_pl and not re.search(r"\b(?:all\s+rights|inc|ltd|llc|corp)\b", m_pl.group(1), re.I):
                        place = _clean_line(m_pl.group(1))
        if not pub_year:
            m_yr = re.search(r"(?:©|Copyright\s*(?:©)?|First\s+published(?:\s+in)?)\s*((?:19|20)\d{2})\b", flat, flags=re.IGNORECASE)
            if m_yr:
                pub_year = m_yr.group(1)
        if not isbn:
            m_isbn = re.search(r"ISBN(?:-1[03])?[:\s]+((?:97[89][-\s]?)?\d[-\d\s]{8,14}[\dxX])\b", flat, flags=re.IGNORECASE)
            if m_isbn:
                digits = re.sub(r"[^0-9Xx]", "", m_isbn.group(1))
                if len(digits) in (10, 13):
                    isbn = digits
        if title and author and pub_year and publisher:
            break
    return title, author, publisher, pub_year, isbn, place


def _extract_title_page_heuristic(doc: fitz.Document, start_idx: int = 0) -> Tuple[str, str]:
    """Extracts (title, author) from the largest typography on the first non-cover-sheet pages."""
    best_title = ""
    best_author = ""
    end_idx = min(len(doc), start_idx + 4)
    for idx in range(start_idx, end_idx):
        page = doc[idx]
        txt = page.get_text("text") or ""
        if _COVER_SHEET_RE.search(txt[:800]) or re.search(r"\bEditorial\s+Board\b", txt[:600], re.IGNORECASE) or len(txt.strip()) < 15:
            continue
        lines_meta: List[Tuple[float, str]] = []
        for b in page.get_text("dict").get("blocks", []):
            if b.get("type") != 0:
                continue
            for ln in b.get("lines", []):
                spans = [s for s in ln.get("spans", []) if (s.get("text") or "").strip()]
                if not spans:
                    continue
                line_txt = _clean_line("".join(s.get("text", "") for s in spans))
                if not line_txt or len(line_txt) > 160:
                    continue
                max_sz = max(float(s.get("size") or 0.0) for s in spans)
                lines_meta.append((max_sz, line_txt))
        if not lines_meta:
            continue
        max_font = max(sz for sz, _ in lines_meta)
        if max_font < 13.0:
            continue
        title_lines = [t for sz, t in lines_meta if sz >= max_font - 1.5 and not re.match(r"^(?:part|chapter)\b", t, re.I)]
        cand_title = _clean_line(" ".join(title_lines[:3]))
        if _is_usable_title(cand_title):
            best_title = _format_toc_title(cand_title) if cand_title.isupper() else cand_title
            # Look for an author line (smaller than title, >= 10pt, 2-5 capitalized words)
            for sz, t in lines_meta:
                if sz < max_font - 1.5 and sz >= 10.0 and t not in title_lines:
                    if re.match(r"^(?:by\s+)?[A-Z][a-z]+(?:\s+[A-Z]\.?)?\s+[A-Z][a-z\-]+(?:\s+(?:and|&)\s+[A-Z][a-z]+\s+[A-Z][a-z\-]+)?$", t):
                        best_author = re.sub(r"^by\s+", "", t, flags=re.IGNORECASE).strip()
                        break
            break
    return best_title, best_author


def extract_pdf_biblio_and_cover(
    pdf_path: Path,
    fallback_title: str = "",
    fallback_author: str = "",
    allow_crossref: bool = True,
) -> Tuple[dict, int, Optional[bytes]]:
    """
    Extracts rich bibliographic metadata dict, page_count, and cover JPEG bytes from a PDF.
    """
    with fitz.open(str(pdf_path)) as doc:
        page_count = len(doc)
        meta = doc.metadata or {}
        meta_title = (meta.get("title") or "").strip()
        meta_author = (meta.get("author") or "").strip()
        meta_pub = ""
        for k in ("publisher", "subject"):
            v = (meta.get(k) or "").strip()
            if v and len(v) < 80 and not v.lower().startswith(("http", "doi:")):
                meta_pub = v
                break

        front_limit = min(page_count, 8)
        front_texts = [(doc[i].get_text("text") or "") for i in range(front_limit)]

        cover_page_idx = 0
        if page_count >= 2 and _COVER_SHEET_RE.search(front_texts[0][:1000]):
            cover_page_idx = 1

        cip_title, cip_author, cip_pub, cip_year, cip_isbn, cip_place = _extract_loc_cip_metadata(front_texts)

        doi_found = ""
        cr_info: dict = {}
        for blob in [meta.get("subject") or "", meta.get("keywords") or ""] + front_texts[:6]:
            m = _DOI_RE.search(blob)
            if m:
                doi_found = m.group(1).rstrip(".,;:) ]")
                break
        if allow_crossref and doi_found:
            cr_info = lookup_crossref_doi(doi_found)

        cr_title = cr_info.get("title", "")
        cr_author = cr_info.get("author", "")
        cr_pub = cr_info.get("publisher", "")

        tp_title = tp_author = ""
        if not (cr_title or cip_title or _is_usable_title(meta_title)):
            tp_title, tp_author = _extract_title_page_heuristic(doc, start_idx=cover_page_idx)
        else:
            if cip_title and not cr_title:
                # Prefer title-page capitalization for the main title prefix if it matches CIP case-insensitively
                tp_title, tp_author = _extract_title_page_heuristic(doc, start_idx=cover_page_idx)
                if tp_title and cip_title.lower().startswith(tp_title.lower()):
                    cip_title = tp_title + cip_title[len(tp_title) :]
            elif not (cr_author or cip_author or meta_author):
                _, tp_author = _extract_title_page_heuristic(doc, start_idx=cover_page_idx)

        safe_fallback_title = fallback_title if _is_usable_title(fallback_title) else ""
        final_title = _clean_line(
            cr_title
            or cip_title
            or (meta_title if _is_usable_title(meta_title) else "")
            or tp_title
            or safe_fallback_title
            or pdf_path.stem
        )
        final_author = _clean_line(cr_author or cip_author or meta_author or tp_author or fallback_author)
        final_pub = _clean_line(cr_pub or cip_pub or meta_pub)
        biblio = {
            "title": final_title,
            "author": final_author,
            "publisher": final_pub,
            "pub_year": cr_info.get("pub_year") or cip_year or "",
            "entry_type": cr_info.get("entry_type") or ("article" if page_count <= 60 and cr_info.get("container_title") else ""),
            "container_title": cr_info.get("container_title") or "",
            "volume": cr_info.get("volume") or "",
            "issue": cr_info.get("issue") or "",
            "pages": cr_info.get("pages") or "",
            "place": cr_info.get("place") or cip_place or "",
            "doi": cr_info.get("doi") or doi_found or "",
            "isbn": cr_info.get("isbn") or cip_isbn or "",
        }

        cover_bytes: Optional[bytes] = None
        if page_count > 0:
            try:
                pg = doc[min(cover_page_idx, page_count - 1)]
                scale = min(1.2, 280.0 / max(pg.rect.width, 1.0))
                pix = pg.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                cover_bytes = pix.tobytes("jpeg", jpg_quality=72)
            except Exception:
                cover_bytes = None

    return biblio, page_count, cover_bytes


def extract_pdf_metadata_and_cover(
    pdf_path: Path,
    fallback_title: str = "",
    fallback_author: str = "",
    allow_crossref: bool = True,
) -> Tuple[str, str, str, int, Optional[bytes]]:
    """Backwards-compatible wrapper returning (title, author, publisher, page_count, cover_bytes)."""
    biblio, page_count, cover_bytes = extract_pdf_biblio_and_cover(
        pdf_path, fallback_title=fallback_title, fallback_author=fallback_author, allow_crossref=allow_crossref
    )
    return biblio["title"], biblio["author"], biblio["publisher"], page_count, cover_bytes


def render_pdf_cover(pdf_path: Path, max_width: int = 420) -> Optional[bytes]:
    """Renders cover page of a PDF to a JPEG thumbnail (skipping download cover sheets)."""
    try:
        with fitz.open(str(pdf_path)) as doc:
            if len(doc) == 0:
                return None
            idx = 0
            if len(doc) >= 2 and _COVER_SHEET_RE.search((doc[0].get_text("text") or "")[:1000]):
                idx = 1
            page = doc[idx]
            rect = page.rect
            scale = min(1.5, max_width / max(rect.width, 1.0))
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            return pix.tobytes("jpeg", jpg_quality=82)
    except Exception:
        return None


PDF_TOC_VERSION = 4

_ROMAN_MAP = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}


def _roman_to_int(s: str) -> Optional[int]:
    s = (s or "").strip().lower()
    if not s or not re.match(r"^[ivxlcdm]+$", s):
        return None
    total = 0
    prev = 0
    for ch in reversed(s):
        val = _ROMAN_MAP[ch]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total if 1 <= total <= 200 else None


def _int_to_roman(n: int) -> str:
    if n < 1 or n > 200:
        return ""
    vals = [(100, "c"), (90, "xc"), (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")]
    out: List[str] = []
    for v, sym in vals:
        while n >= v:
            out.append(sym)
            n -= v
    return "".join(out)


def _extract_page_folio_candidates(page: fitz.Page, max_arabic: int) -> Tuple[List[int], List[int]]:
    """Extracts candidate printed Arabic and Roman page numbers from a page's header/footer bands."""
    h = page.rect.height
    arabic_cands: List[int] = []
    roman_cands: List[int] = []
    for b in page.get_text("dict").get("blocks", []):
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            _, y0, _, y1 = ln["bbox"]
            in_top = y1 < h * 0.14
            in_bot = y0 > h * 0.86
            if not (in_top or in_bot):
                continue
            txt = _clean_line("".join(s.get("text", "") for s in ln.get("spans", [])))
            if not txt or len(txt) > 110:
                continue
            # Standalone Arabic or Roman folio (header or footer)
            m = re.match(r"^(\d{1,4})$", txt)
            if m:
                v = int(m.group(1))
                if 1 <= v <= max_arabic:
                    arabic_cands.append(v)
                continue
            m = re.match(r"^([ivxlcdm]{1,6})$", txt, re.IGNORECASE)
            if m:
                rv = _roman_to_int(m.group(1))
                if rv and 1 <= rv <= 80:
                    roman_cands.append(rv)
                continue
            # Running header with page number at start or end (top band only, avoiding footnotes at bottom)
            if in_top:
                m = (
                    re.match(r"^(\d{1,4})\s*(?:[•·|–—-]|\s)\s*\S", txt)
                    or re.search(r"\S\s*(?:[•·|–—-]|\s)\s*(\d{1,4})$", txt)
                )
                if m:
                    v = int(m.group(1))
                    if 1 <= v <= max_arabic:
                        arabic_cands.append(v)
                    continue
                m = (
                    re.match(r"^([ivxlcdm]{1,6})\s*[•·|–—-]\s*\S", txt, re.IGNORECASE)
                    or re.search(r"\S\s*[•·|–—-]\s*([ivxlcdm]{1,6})$", txt, re.IGNORECASE)
                )
                if m:
                    rv = _roman_to_int(m.group(1))
                    if rv and 1 <= rv <= 80:
                        roman_cands.append(rv)
    return arabic_cands, roman_cands


def extract_pdf_page_labels(doc: fitz.Document) -> List[str]:
    """
    Detects per-page printed page labels (Arabic body + Roman front matter) across the entire PDF.
    Handles variable offsets caused by stripped blank verso pages (common in Brill/academic PDFs)
    as well as journal articles starting on arbitrary page numbers (e.g. pp. 412-435).
    Returns a 0-indexed list of length len(doc), or [] if no reliable printed pagination is found.
    """
    n = len(doc)
    if n < 3:
        return []

    max_arabic = max(n + 150, 2500)
    raw_ar: Dict[int, List[int]] = {}
    raw_ro: Dict[int, List[int]] = {}
    for i in range(n):
        ar, ro = _extract_page_folio_candidates(doc[i], max_arabic)
        if ar:
            raw_ar[i + 1] = ar
        if ro and i < 65:
            raw_ro[i + 1] = ro

    # Verify Arabic anchors via local offset consensus (printed[p+dp] - printed[p] == dp)
    verified_ar: Dict[int, int] = {}
    for pno, cands in sorted(raw_ar.items()):
        for v in cands:
            off = pno - v
            if not (-2500 <= off <= 120):
                continue
            support = 0
            for dp in range(-4, 5):
                if dp == 0:
                    continue
                nb = pno + dp
                if nb in raw_ar and (nb - off) in raw_ar[nb]:
                    support += 1
            if support >= 1:
                verified_ar[pno] = v
                break

    # Keep only monotonically increasing Arabic anchors (filters any rare spurious match)
    anchors: List[Tuple[int, int]] = []
    if verified_ar:
        # Filter outliers whose offset is wildly far from the document's dominant offset range
        all_offs = [pno - v for pno, v in verified_ar.items()]
        med_off = int(statistics.median(all_offs))
        filtered = [
            (pno, v)
            for pno, v in sorted(verified_ar.items())
            if abs((pno - v) - med_off) <= 45
        ]
        last_v = 0
        for pno, v in filtered:
            if v > last_v:
                anchors.append((pno, v))
                last_v = v

    min_anchors = 3 if n < 15 else 5
    if len(anchors) < min_anchors:
        return []

    verified_ar = dict(anchors)

    # Verify Roman front-matter anchors
    verified_ro: Dict[int, int] = {}
    for pno, cands in sorted(raw_ro.items()):
        for rv in cands:
            off = pno - rv
            if not (-5 <= off <= 30):
                continue
            support = 0
            for dp in range(-4, 5):
                if dp == 0:
                    continue
                nb = pno + dp
                if nb in raw_ro and (nb - off) in raw_ro[nb]:
                    support += 1
            if support >= 1:
                verified_ro[pno] = rv
                break

    labels: List[str] = [""] * n
    first_ar_pdf, first_ar_val = anchors[0]
    if first_ar_val <= 20:
        body_start_pdf = max(1, first_ar_pdf - (first_ar_val - 1))
    else:
        # Journal article starting on an interior journal page (e.g. p. 412)
        has_cover_sheet = n >= 2 and bool(_COVER_SHEET_RE.search((doc[0].get_text("text") or "")[:1000]))
        body_start_pdf = 2 if (has_cover_sheet and first_ar_pdf >= 2) else 1

    # Fill Arabic labels from body_start_pdf through end of PDF
    for pno in range(body_start_pdf, n + 1):
        if pno in verified_ar:
            labels[pno - 1] = str(verified_ar[pno])
        else:
            # Prefer backward interpolation from the next anchor so chapter openers after a stripped blank verso
            # get their exact printed page (e.g. p. 41 before p. 42, skipping stripped verso p. 40).
            nxt = next(((ap, av) for ap, av in anchors if ap > pno), None)
            prv = next(((ap, av) for ap, av in reversed(anchors) if ap < pno), None)
            if nxt and (nxt[0] - pno) <= 5:
                val = nxt[1] - (nxt[0] - pno)
                if val >= 1 and (not prv or val > prv[1]):
                    labels[pno - 1] = str(val)
                elif prv:
                    labels[pno - 1] = str(prv[1] + (pno - prv[0]))
            elif prv and (pno - prv[0]) <= 5:
                labels[pno - 1] = str(prv[1] + (pno - prv[0]))

    # Fill Roman labels for front matter (< body_start_pdf)
    if verified_ro and body_start_pdf > 1:
        ro_anchors = sorted((pno, rv) for pno, rv in verified_ro.items() if pno < body_start_pdf)
        for pno in range(1, body_start_pdf):
            if pno in verified_ro:
                labels[pno - 1] = _int_to_roman(verified_ro[pno])
            elif ro_anchors:
                nxt = next(((ap, av) for ap, av in ro_anchors if ap > pno), None)
                prv = next(((ap, av) for ap, av in reversed(ro_anchors) if ap < pno), None)
                if nxt:
                    rv = nxt[1] - (nxt[0] - pno)
                    if rv >= 1:
                        labels[pno - 1] = _int_to_roman(rv)
                elif prv:
                    rv = prv[1] + (pno - prv[0])
                    if rv >= 1:
                        labels[pno - 1] = _int_to_roman(rv)

    return labels if any(labels) else []


def _clean_line(s: str) -> str:
    cleaned = re.sub(r"[\u00ad\u200b\u200c\u200d\ufeff]", "", (s or "")).replace("\u00a0", " ")
    return re.sub(r"\s+", " ", cleaned).strip()


def _estimate_folio_offsets(doc: fitz.Document) -> Tuple[Optional[int], Optional[int]]:
    """
    Estimates (arabic_offset, roman_offset) where:
      pdf_page_1based = printed_page + offset
    by sampling header/footer page folios across the document.
    """
    page_count = len(doc)
    arabic_offsets: Counter = Counter()
    roman_offsets: Counter = Counter()

    # Sample roman folios in first 35 pages
    for idx in range(min(page_count, 35)):
        page = doc[idx]
        h = page.rect.height
        for b in page.get_text("dict").get("blocks", []):
            if b.get("type") != 0:
                continue
            for ln in b.get("lines", []):
                _, y0, _, y1 = ln["bbox"]
                if not (y1 < h * 0.14 or y0 > h * 0.86):
                    continue
                txt = _clean_line("".join(s.get("text", "") for s in ln.get("spans", [])))
                m_rom = re.match(r"^([ivxlcdm]{1,6})$", txt, re.IGNORECASE)
                if m_rom:
                    rval = _roman_to_int(m_rom.group(1))
                    if rval and 1 <= rval <= 60:
                        off = (idx + 1) - rval
                        if -5 <= off <= 25:
                            roman_offsets[off] += 1

    # Sample arabic folios across pages 5..min(page_count, 90)
    start_i = min(5, page_count // 6)
    end_i = min(page_count, start_i + 80)
    for idx in range(start_i, end_i):
        page = doc[idx]
        h = page.rect.height
        for b in page.get_text("dict").get("blocks", []):
            if b.get("type") != 0:
                continue
            for ln in b.get("lines", []):
                _, y0, _, y1 = ln["bbox"]
                if not (y1 < h * 0.14 or y0 > h * 0.86):
                    continue
                txt = _clean_line("".join(s.get("text", "") for s in ln.get("spans", [])))
                m = (
                    re.match(r"^(\d{1,4})$", txt)
                    or re.search(r"(?:^|\s)(\d{1,4})$", txt)
                    or re.match(r"^(\d{1,4})\s+", txt)
                )
                if m:
                    printed = int(m.group(1))
                    if 1 <= printed <= page_count:
                        off = (idx + 1) - printed
                        if -20 <= off <= 80:
                            arabic_offsets[off] += 1

    best_arabic = None
    if arabic_offsets:
        val, cnt = arabic_offsets.most_common(1)[0]
        if cnt >= 3:
            best_arabic = val

    best_roman = None
    if roman_offsets:
        val, cnt = roman_offsets.most_common(1)[0]
        if cnt >= 2:
            best_roman = val

    return best_arabic, best_roman


def _format_toc_title(raw: str) -> str:
    t = _clean_line(raw).strip(" .·•-–—:")
    if not t:
        return ""
    # Fix OCR/PDF hyphenation artifacts like "Acknowl edgments" -> keep normal spaces, collapse stray internal splits
    letters = [c for c in t if c.isalpha()]
    all_caps = bool(letters and sum(1 for c in letters if c.isupper()) / len(letters) > 0.85 and len(t) > 4)
    # Detect PDF small-caps encoding glitches like "StapLe beCOmingS", "intrOduCtiOn", "COnCLuSiOn"
    weird_smallcaps = bool(re.search(r"[a-z][A-Z]{1,}[a-z]|[a-z][A-Z]$|^[a-z].*[A-Z]", t))
    if all_caps or weird_smallcaps:
        small = {"a", "an", "and", "as", "at", "by", "for", "from", "in", "of", "on", "or", "the", "to", "with"}
        words = t.lower().split()
        out = []
        for wi, w in enumerate(words):
            if wi > 0 and w in small:
                out.append(w)
            elif w.startswith("(") and len(w) > 1:
                out.append("(" + w[1:2].upper() + w[2:])
            else:
                out.append(w[:1].upper() + w[1:])
        t = " ".join(out)
    return t


def _extract_visual_lines(page: fitz.Page) -> List[Tuple[float, float, str]]:
    """
    Reconstructs visual horizontal lines from a PDF page's text dict,
    grouping spans within ~4.5pt vertically and sorting left-to-right.
    Returns list of (y0, y1, joined_text).
    """
    blocks = page.get_text("dict").get("blocks", [])
    y_rows: List[Tuple[float, float, float, str]] = []
    for b in blocks:
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            x0, y0, x1, y1 = ln["bbox"]
            txt = _clean_line("".join(s.get("text", "") for s in ln.get("spans", [])))
            if txt:
                y_rows.append((y0, y1, x0, txt))
    y_rows.sort(key=lambda r: (r[0], r[2]))

    grouped: List[Tuple[float, float, List[Tuple[float, str]]]] = []
    for y0, y1, x0, txt in y_rows:
        if not grouped or abs(y0 - grouped[-1][0]) > 4.5:
            grouped.append((y0, y1, [(x0, txt)]))
        else:
            gy0, gy1, items = grouped[-1]
            items.append((x0, txt))
            grouped[-1] = (gy0, max(gy1, y1), items)

    out: List[Tuple[float, float, str]] = []
    for gy0, gy1, items in grouped:
        items.sort(key=lambda r: r[0])
        joined = "  ".join(t for _, t in items)
        out.append((gy0, gy1, joined))
    return out


def _is_contents_heading(line: str) -> bool:
    clean = _clean_line(line)
    if not clean:
        return False
    if re.match(r"^(?:(?:brief|detailed|full)\s+)?(?:table\s+of\s+)?contents$", clean, re.IGNORECASE):
        return True
    # Spaced-out letters: "C O N T E N T S" or "T A B L E  O F  C O N T E N T S"
    compact = re.sub(r"\s+", "", clean).lower()
    if compact in ("contents", "tableofcontents") and len(clean) <= 40:
        return True
    return False


_TOC_NUM_END_RE = re.compile(r"^.+?(?:\s+|\s*\.{2,}\s*)(?:\d{1,4}|[ivxlcdm]{1,6})$", re.IGNORECASE)
_TOC_KEYWORD_RE = re.compile(
    r"\b(?:introduction|chapter|acknowledg(?:e)?ments?|preface|foreword|prologue|epilogue|conclusion|notes|endnotes|references|bibliography|works\s+cited|index|appendix)\b",
    re.IGNORECASE,
)


def _detect_toc_from_printed_contents(
    doc: fitz.Document, page_labels: Optional[List[str]] = None
) -> List[Tuple[int, str, int]]:
    """
    Tier 2: Parses a printed Table of Contents in the first ~25 pages and maps
    printed page numbers (arabic & roman) to 1-based PDF page numbers.
    Uses exact per-page `page_labels` when available (handling stripped blank verso pages),
    falling back to `_estimate_folio_offsets`.
    Returns list of (level, title, pdf_page_1based).
    """
    page_count = len(doc)
    if page_count < 10:
        return []

    scan_limit = min(page_count, 25)
    visual_cache: Dict[int, List[Tuple[float, float, str]]] = {}

    def _get_vlines(p_idx: int) -> List[Tuple[float, float, str]]:
        if p_idx not in visual_cache:
            visual_cache[p_idx] = _extract_visual_lines(doc[p_idx])
        return visual_cache[p_idx]

    def _count_num_endings(vlines: List[Tuple[float, float, str]]) -> int:
        cnt = 0
        for _, _, txt in vlines:
            c = _clean_line(txt)
            if not c or re.match(r"^(?:\d{1,4}|[ivxlcdm]{1,6})$", c, re.IGNORECASE):
                continue
            if _TOC_NUM_END_RE.match(c):
                cnt += 1
        return cnt

    toc_pages: List[int] = []
    # Pass 1: Look for an explicit "Contents" / "Table of Contents" heading anywhere in visual lines
    for i in range(scan_limit):
        vlines = _get_vlines(i)
        if any(_is_contents_heading(txt) for _, _, txt in vlines):
            own_nums = _count_num_endings(vlines)
            next_nums = _count_num_endings(_get_vlines(i + 1)) if (i + 1) < scan_limit else 0
            if own_nums < 2 and next_nums < 3:
                continue
            toc_pages.append(i)
            for nxt in range(i + 1, min(i + 10, scan_limit)):
                if _count_num_endings(_get_vlines(nxt)) >= 3:
                    toc_pages.append(nxt)
                else:
                    break
            break

    # Pass 2: Fallback for TOC pages whose heading is a graphic or omitted
    if not toc_pages:
        for i in range(min(page_count, 20)):
            vlines = _get_vlines(i)
            if _count_num_endings(vlines) >= 5:
                joined_blob = " ".join(txt for _, _, txt in vlines)
                if len(set(m.lower() for m in _TOC_KEYWORD_RE.findall(joined_blob))) >= 2:
                    toc_pages.append(i)
                    for nxt in range(i + 1, min(i + 10, scan_limit)):
                        if _count_num_endings(_get_vlines(nxt)) >= 3:
                            toc_pages.append(nxt)
                        else:
                            break
                    break

    if not toc_pages:
        return []

    # Build exact printed-label -> 1-based PDF page lookup when page_labels are available
    label_to_pdf: Dict[str, int] = {}
    if page_labels:
        for idx, lbl in enumerate(page_labels):
            key = (lbl or "").strip().lower()
            if key and key not in label_to_pdf:
                label_to_pdf[key] = idx + 1

    arabic_off, roman_off = _estimate_folio_offsets(doc)
    if arabic_off is None and not label_to_pdf:
        return []

    def _map_arabic_to_pdf(printed_pg: int) -> Optional[int]:
        if str(printed_pg) in label_to_pdf:
            return label_to_pdf[str(printed_pg)]
        if arabic_off is not None:
            return printed_pg + arabic_off
        return None

    # Collect visual rows with vertical geometry across all TOC pages
    raw_rows: List[Tuple[int, float, float, str]] = []
    for p_idx in toc_pages:
        for y0, y1, joined in _get_vlines(p_idx):
            clean = _clean_line(joined)
            if not clean or _is_contents_heading(clean):
                continue
            # Skip standalone page numbers (folio of the TOC page itself)
            if re.match(r"^(?:\d{1,4}|[ivxlcdm]{1,6})$", clean, re.IGNORECASE):
                continue
            raw_rows.append((p_idx, y0, y1, clean))

    # Parse entries (including multi-entry lines like "Notes 239  References 271  Index 289")
    multi_back_re = re.compile(
        r"\b(Notes|Endnotes|References|Bibliography|Works Cited|Index|Glossary|Appendix(?:\s+[A-Z0-9]+)?|Acknowledgments?|Preface|Conclusion|Epilogue)\s+(\d{1,4})\b",
        re.IGNORECASE,
    )
    new_item_start_re = re.compile(
        r"^(?:\d{1,2}\s+\S|chapter\s+|part\s+|(?:notes|endnotes|references|bibliography|works\s+cited|index|glossary|appendix|conclusion|epilogue|afterword)\b)",
        re.IGNORECASE,
    )

    entries: List[Tuple[int, str, int]] = []
    pending_prefix = ""
    last_entry_row_idx = -10
    toc_end_1based = toc_pages[-1] + 1

    for row_idx, (p_idx, y0, y1, clean) in enumerate(raw_rows):
        # Check multi-entry backmatter line (e.g. "Notes 239  References 271  Index 289")
        multi_hits = list(multi_back_re.finditer(clean))
        if len(multi_hits) >= 2:
            pending_prefix = ""
            for mh in multi_hits:
                title = _format_toc_title(mh.group(1))
                pg_pdf = _map_arabic_to_pdf(int(mh.group(2)))
                if pg_pdf is not None and toc_end_1based < pg_pdf <= page_count:
                    entries.append((1, title, pg_pdf))
                    last_entry_row_idx = row_idx
            continue

        # Standard line ending in arabic page number: "1  STAPLE BECOMINGS  39"
        m_ar = re.match(r"^(.+?)(?:\s*\.{2,}\s*|\s+)(\d{1,4})$", clean)
        if m_ar:
            raw_title = (f"{pending_prefix} {m_ar.group(1)}" if pending_prefix else m_ar.group(1)).strip()
            pending_prefix = ""
            printed_pg = int(m_ar.group(2))
            pdf_pg = _map_arabic_to_pdf(printed_pg)
            title = _format_toc_title(raw_title)
            # Format leading chapter number cleanly: "1 Staple Becomings" -> "1. Staple Becomings"
            m_chnum = re.match(r"^(\d{1,2})\s+([A-Za-z].+)$", title)
            if m_chnum:
                title = f"{m_chnum.group(1)}. {m_chnum.group(2)}"
            if pdf_pg is not None and len(title) >= 3 and toc_end_1based <= pdf_pg <= page_count:
                entries.append((1, title, pdf_pg))
                last_entry_row_idx = row_idx
            continue

        # Frontmatter line ending in roman numeral: "Preface ix", "Acknowledgments xvii"
        m_rom = re.match(r"^(.+?)(?:\s*\.{2,}\s*|\s+)([ivxlcdm]{1,6})$", clean, re.IGNORECASE)
        if m_rom:
            rval = _roman_to_int(m_rom.group(2))
            if rval:
                raw_title = (f"{pending_prefix} {m_rom.group(1)}" if pending_prefix else m_rom.group(1)).strip()
                pending_prefix = ""
                title = _format_toc_title(raw_title)
                # Use exact page_labels, calibrated roman offset, or fall back to matching the title on front pages
                pdf_pg: Optional[int] = None
                rom_key = m_rom.group(2).strip().lower()
                if rom_key in label_to_pdf:
                    pdf_pg = label_to_pdf[rom_key]
                elif roman_off is not None:
                    cand = rval + roman_off
                    if 1 <= cand <= page_count:
                        pdf_pg = cand
                else:
                    # Search frontmatter pages (after TOC page, before printed page 1) for this heading
                    search_end = min(page_count, max(toc_end_1based + 2, (arabic_off or 20) + 1))
                    first_word = re.sub(r"[^a-z]", "", (title.split()[0] if title else "").lower())
                    if len(first_word) >= 4:
                        for fp_idx in range(toc_end_1based, search_end):
                            head_txt = (doc[fp_idx].get_text("text") or "")[:300].lower()
                            if first_word in head_txt:
                                pdf_pg = fp_idx + 1
                                # Calibrate roman_off from this match for remaining roman entries!
                                roman_off = pdf_pg - rval
                                break
                if pdf_pg is not None and len(title) >= 3:
                    entries.append((1, title, pdf_pg))
                    last_entry_row_idx = row_idx
                continue

        # Check whether an unnumbered line is a subtitle directly underneath the previous entry
        # (e.g. "Introduction  1" followed tightly by "On the Move", then a larger gap before "1  Chapter...  35")
        is_part_header = bool(re.match(r"^part\s+(?:[ivx\d]+|one|two|three|four|five)\b", clean, re.IGNORECASE))
        if (
            entries
            and not pending_prefix
            and not is_part_header
            and row_idx == last_entry_row_idx + 1
            and raw_rows[last_entry_row_idx][0] == p_idx
            and len(clean) <= 80
            and not re.match(r"^(?:chapter\s+\d+|\d{1,2})$", clean, re.IGNORECASE)
        ):
            prev_y1 = raw_rows[last_entry_row_idx][2]
            gap_prev = max(0.0, y0 - prev_y1)
            next_row = raw_rows[row_idx + 1] if (row_idx + 1) < len(raw_rows) and raw_rows[row_idx + 1][0] == p_idx else None
            gap_next = max(0.0, next_row[1] - y1) if next_row else 999.0
            next_is_new = bool(next_row and new_item_start_re.match(next_row[3]))
            if gap_prev <= 14.0 and (gap_prev < gap_next * 0.78 or next_is_new):
                lvl, prev_title, prev_pg = entries[-1]
                sub = _format_toc_title(clean)
                if sub and sub.lower() not in prev_title.lower():
                    entries[-1] = (lvl, f"{prev_title}: {sub}", prev_pg)
                continue

        # Otherwise might be a wrapped title or "Chapter 1" line preceding the next line
        if len(clean) <= 90 and not is_part_header:
            pending_prefix = f"{pending_prefix} {clean}".strip() if pending_prefix else clean
        else:
            pending_prefix = ""

    # Keep monotonically increasing entries by page number
    mono: List[Tuple[int, str, int]] = []
    last_pg = 0
    for lvl, title, pg in entries:
        if pg > last_pg:
            mono.append((lvl, title, pg))
            last_pg = pg

    return mono if len(mono) >= 3 else []


def _detect_toc_from_headings(doc: fitz.Document) -> List[Tuple[int, str, int]]:
    """
    Tier 3: Visual chapter-opener heading scan when a PDF has neither embedded bookmarks
    nor a parseable printed Contents page.
    """
    page_count = len(doc)
    if page_count < 20:
        return []

    # Estimate typical body font size from a sample of interior pages
    size_counts: Counter = Counter()
    sample_start = min(15, page_count // 5)
    for idx in range(sample_start, min(page_count, sample_start + 30)):
        for b in doc[idx].get_text("dict").get("blocks", []):
            if b.get("type") != 0:
                continue
            for ln in b.get("lines", []):
                for sp in ln.get("spans", []):
                    t = (sp.get("text") or "").strip()
                    if len(t) >= 4:
                        size_counts[round(float(sp.get("size") or 10.0), 1)] += len(t)
    body_sz = size_counts.most_common(1)[0][0] if size_counts else 10.5

    heading_re = re.compile(
        r"^(?:chapter\s+(?:\d+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b|"
        r"preface\b|foreword\b|prologue\b|introduction\b|conclusion\b|epilogue\b|afterword\b|"
        r"notes\b|endnotes\b|bibliography\b|references\b|works\s+cited\b|index\b)",
        re.IGNORECASE,
    )

    entries: List[Tuple[int, str, int]] = []
    for idx in range(page_count):
        page = doc[idx]
        h = page.rect.height
        top_lines: List[Tuple[float, float, str]] = []
        for b in page.get_text("dict").get("blocks", []):
            if b.get("type") != 0:
                continue
            for ln in b.get("lines", []):
                _, y0, _, _ = ln["bbox"]
                if y0 > h * 0.42:
                    continue
                spans = [s for s in ln.get("spans", []) if (s.get("text") or "").strip()]
                if not spans:
                    continue
                txt = _clean_line("".join(s.get("text", "") for s in spans))
                if not txt:
                    continue
                max_sz = max(float(s.get("size") or 0.0) for s in spans)
                top_lines.append((y0, max_sz, txt))

        top_lines.sort(key=lambda r: r[0])
        for li, (_, sz, txt) in enumerate(top_lines):
            if sz >= body_sz * 1.25 and heading_re.match(txt) and len(txt) < 110:
                title = _format_toc_title(txt)
                if li + 1 < len(top_lines) and top_lines[li + 1][1] >= body_sz * 1.15:
                    nxt = _format_toc_title(top_lines[li + 1][2])
                    if nxt and len(nxt) < 90 and not heading_re.match(nxt):
                        title = f"{title}: {nxt}"
                entries.append((1, title, idx + 1))
                break

    return entries if len(entries) >= 3 else []


def parse_pdf_file(pdf_path: Path, fallback_title: str = "", fallback_author: str = "") -> Tuple[dict, List[Tuple[int, str, str]], Optional[bytes]]:
    """
    Parses a PDF into a Folio-compatible manifest, chapter plain-text tuples for FTS5,
    and an optional JPEG cover thumbnail.
    Uses a 3-tier TOC strategy:
      1. Embedded PDF bookmarks (doc.get_toc)
      2. Printed Table of Contents + automatic folio offset calibration
      3. Visual chapter-opener headings
    """
    biblio, _, cover_bytes = extract_pdf_biblio_and_cover(
        pdf_path, fallback_title=fallback_title, fallback_author=fallback_author, allow_crossref=True
    )
    title = biblio["title"]
    author = biblio["author"]
    publisher = biblio["publisher"]

    with fitz.open(str(pdf_path)) as doc:
        page_count = len(doc)
        page_labels = extract_pdf_page_labels(doc)

        # Tier 1: Embedded PDF bookmarks
        raw_toc = doc.get_toc(simple=True) or []
        valid_toc: List[Tuple[int, str, int]] = [
            (int(lvl), _clean_line(str(t or "")), max(1, min(page_count, int(pg))))
            for lvl, t, pg in raw_toc
            if str(t or "").strip() and isinstance(pg, (int, float)) and int(pg) >= 1
        ]
        toc_source = "bookmarks"

        # Tier 2: Printed Table of Contents + per-page folio labels
        if len(valid_toc) < 2 and page_count >= 10:
            printed_toc = _detect_toc_from_printed_contents(doc, page_labels=page_labels)
            if printed_toc:
                valid_toc = printed_toc
                toc_source = "printed_toc"

        # Tier 3: Visual chapter-opener headings
        if len(valid_toc) < 2 and page_count >= 20:
            heading_toc = _detect_toc_from_headings(doc)
            if heading_toc:
                valid_toc = heading_toc
                toc_source = "headings"

        # Build chapter page ranges from TOC entries if available
        chapters: List[dict] = []
        if len(valid_toc) >= 2 and page_count > 0:
            min_lvl = min(lvl for lvl, _, _ in valid_toc)
            lvl1 = [(t, pg) for lvl, t, pg in valid_toc if lvl == min_lvl]
            lvl2 = [(t, pg) for lvl, t, pg in valid_toc if lvl == min_lvl + 1]
            # If level 1 is mostly Part wrappers (Part I, Part II) and level 2 has the real chapters, include level 2
            part_cnt = sum(1 for t, _ in lvl1 if re.match(r"^part\s+[ivx\d]+\b", t, re.IGNORECASE))
            if part_cnt >= 2 and len(lvl2) >= 3:
                top_entries = [
                    (t, pg)
                    for lvl, t, pg in valid_toc
                    if lvl == min_lvl + 1 or (lvl == min_lvl and not re.match(r"^part\s+[ivx\d]+\b", t, re.IGNORECASE))
                ]
            else:
                top_entries = lvl1 if len(lvl1) >= 2 else [(t, pg) for _, t, pg in valid_toc]

            deduped: List[Tuple[str, int]] = []
            seen_pages = set()
            for t, pg in top_entries:
                if pg not in seen_pages:
                    seen_pages.add(pg)
                    deduped.append((t, pg))
            deduped.sort(key=lambda x: x[1])

            if deduped and deduped[0][1] > 1:
                deduped.insert(0, ("Front Matter", 1))

            for idx, (ch_title, start_pg) in enumerate(deduped):
                if idx + 1 < len(deduped):
                    end_pg = max(start_pg, deduped[idx + 1][1] - 1)
                else:
                    end_pg = page_count
                chapters.append(
                    {
                        "index": idx,
                        "href": f"page:{start_pg}",
                        "title": ch_title,
                        "start_page": start_pg,
                        "end_page": end_pg,
                        "word_count": 0,
                    }
                )
        elif page_count > 0:
            toc_source = "page_chunks"
            if page_count <= 35:
                chapters.append(
                    {
                        "index": 0,
                        "href": "page:1",
                        "title": f"Full Text (pp. 1–{page_count})",
                        "start_page": 1,
                        "end_page": page_count,
                        "word_count": 0,
                    }
                )
            else:
                chunk_size = 20
                idx = 0
                for start_pg in range(1, page_count + 1, chunk_size):
                    end_pg = min(page_count, start_pg + chunk_size - 1)
                    chapters.append(
                        {
                            "index": idx,
                            "href": f"page:{start_pg}",
                            "title": f"Pages {start_pg}–{end_pg}",
                            "start_page": start_pg,
                            "end_page": end_pg,
                            "word_count": 0,
                        }
                    )
                    idx += 1

        # Extract plain text per chapter for FTS5 and word counts
        chapter_plain_texts: List[Tuple[int, str, str]] = []
        for ch in chapters:
            parts: List[str] = []
            for pno in range(ch["start_page"] - 1, min(page_count, ch["end_page"])):
                try:
                    txt = doc[pno].get_text("text") or ""
                    if txt.strip():
                        parts.append(f"[p. {pno + 1}]\n{txt.strip()}")
                except Exception:
                    pass
            joined = "\n\n".join(parts)
            ch["word_count"] = len(joined.split())
            chapter_plain_texts.append((ch["index"], ch["title"], joined))

        def _chapter_for_page(pg: int) -> int:
            for ch in chapters:
                if ch["start_page"] <= pg <= ch["end_page"]:
                    return ch["index"]
            return 0

        toc_out: List[dict] = []
        if valid_toc:
            min_lvl = min(lvl for lvl, _, _ in valid_toc)
            for lvl, t, pg in valid_toc:
                toc_out.append(
                    {
                        "title": t,
                        "href": f"page:{pg}",
                        "page": pg,
                        "level": max(0, lvl - min_lvl),
                        "chapter_index": _chapter_for_page(pg),
                    }
                )
        else:
            for ch in chapters:
                toc_out.append(
                    {
                        "title": ch["title"],
                        "href": ch["href"],
                        "page": ch["start_page"],
                        "level": 0,
                        "chapter_index": ch["index"],
                    }
                )

    manifest = {
        "format": "pdf",
        "toc_version": PDF_TOC_VERSION,
        "toc_source": toc_source,
        "title": title,
        "author": author,
        "publisher": publisher,
        "pub_year": biblio.get("pub_year", ""),
        "entry_type": biblio.get("entry_type", ""),
        "container_title": biblio.get("container_title", ""),
        "volume": biblio.get("volume", ""),
        "issue": biblio.get("issue", ""),
        "pages": biblio.get("pages", ""),
        "place": biblio.get("place", ""),
        "doi": biblio.get("doi", ""),
        "isbn": biblio.get("isbn", ""),
        "cover_href": "cover.jpg" if cover_bytes else "",
        "opf_dir": "",
        "page_count": page_count,
        "page_labels": page_labels,
        "chapters": chapters,
        "toc": toc_out,
    }
    return manifest, chapter_plain_texts, cover_bytes


def get_pdf_chapter_plain_text(book_id: str, chapter: dict) -> Tuple[str, str]:
    """Extracts plain text for a PDF chapter's page range."""
    pdf_path = BOOKS_DIR / book_id / "book.pdf"
    title = chapter.get("title") or "PDF Section"
    if not pdf_path.is_file():
        return title, ""
    start_pg = max(1, int(chapter.get("start_page") or 1))
    end_pg = max(start_pg, int(chapter.get("end_page") or start_pg))
    parts: List[str] = []
    try:
        with fitz.open(str(pdf_path)) as doc:
            for pno in range(start_pg - 1, min(len(doc), end_pg)):
                txt = (doc[pno].get_text("text") or "").strip()
                if txt:
                    parts.append(f"[p. {pno + 1}]\n{txt}")
    except Exception:
        return title, ""
    return title, "\n\n".join(parts)


def _natural_chapter_sort_key(filename: str) -> Tuple[int, float, str]:
    """Fallback chapter sorter when sibling BookTool is unavailable (e.g. on Railway)."""
    low = filename.lower()
    m_dg = re.match(r"^(\d+(?:\.\d+)?)_pp_", low)
    if m_dg:
        return (1, float(m_dg.group(1)), low)
    if re.search(r"\b(frontmatter|front|half[\s_]+title|title[\s_]+page)\b", low):
        return (0, 0.0, low)
    if re.search(r"\b(contents|toc)\b", low):
        return (0, 1.0, low)
    if re.search(r"\b(preface|foreword|acknowledg)\b", low):
        return (0, 2.0, low)
    if re.search(r"\b(intro|introduction|prologue)\b", low):
        return (0, 3.0, low)
    m_ch = re.search(r"\bch(?:ap(?:ter)?)?\.?\s*(\d+)\b", low)
    if m_ch:
        return (1, float(m_ch.group(1)), low)
    if re.search(r"\b(conclusion|epilogue|afterword)\b", low):
        return (2, 0.0, low)
    if re.search(r"\b(appendix)\b", low):
        return (2, 1.0, low)
    if re.search(r"\b(notes|endnotes)\b", low):
        return (2, 2.0, low)
    if re.search(r"\b(biblio|bibliography|references)\b", low):
        return (2, 3.0, low)
    if re.search(r"\b(index)\b", low):
        return (2, 4.0, low)
    return (1, 500.0, low)


def compile_local_chapters_with_booktool(
    chapter_dir: Path,
    output_dir: Path,
    book_name: str,
) -> Tuple[Path, dict]:
    """
    Compiles a local directory of chapter PDFs into a single full-book PDF with TOC bookmarks.
    Uses the user's BookTool (`booktool.pdf_ops.compile_chapters_to_book_pdf`) when available,
    falling back to a built-in PyMuPDF compiler if BookTool is not on disk (e.g., Railway).
    """
    # Try sibling BookTool first
    if BOOKTOOL_DIR.is_dir():
        parent_str = str(BOOKTOOL_DIR.parent)
        if parent_str not in sys.path:
            sys.path.insert(0, parent_str)
        try:
            from booktool.pdf_ops import compile_chapters_to_book_pdf  # type: ignore

            res = compile_chapters_to_book_pdf(
                inputs=[str(chapter_dir)],
                output_dir=str(output_dir),
                book_name=book_name,
                include_front=True,
                include_toc=True,
                include_backmatter=True,
            )
            return Path(res.output_path), {
                "engine": "booktool",
                "title": res.title,
                "author": res.author,
                "total_pages": res.total_pages,
                "chapter_count": len(res.chapters),
            }
        except Exception as exc:
            print(f"BookTool import/compile failed, falling back to built-in PyMuPDF compiler: {exc}", flush=True)

    # Built-in PyMuPDF fallback compiler (same output convention: "<book_name> - Complete.pdf")
    pdfs = sorted(
        [p for p in chapter_dir.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"],
        key=lambda p: _natural_chapter_sort_key(p.name),
    )
    if not pdfs:
        raise ValueError("No chapter PDFs found to compile.")

    safe_name = re.sub(r'[\\/:*?"<>|]+', " ", book_name).strip() or "Compiled Book"
    out_path = output_dir / f"{safe_name} - Complete.pdf"
    merged = fitz.open()
    try:
        toc_entries: List[list] = []
        cur_page = 1
        for p in pdfs:
            try:
                with fitz.open(str(p)) as src:
                    n_pages = len(src)
                    if n_pages == 0:
                        continue
                    merged.insert_pdf(src)
                    sec_title = re.sub(r"\.pdf$", "", p.name, flags=re.IGNORECASE)
                    sec_title = re.sub(r"^\d+(?:\.\d+)?_pp_[ivxlcdm0-9]+_[ivxlcdm0-9]+_", "", sec_title, flags=re.IGNORECASE)
                    sec_title = sec_title.replace("_", " ").strip()
                    toc_entries.append([1, sec_title, cur_page])
                    cur_page += n_pages
            except Exception as exc:
                print(f"Skipping unreadable chapter PDF {p.name}: {exc}", flush=True)

        if len(merged) == 0:
            raise RuntimeError("Failed to merge any pages from chapter PDFs.")

        if toc_entries:
            merged.set_toc(toc_entries)
        merged.set_metadata({"title": safe_name, "creator": "Folio / BookTool"})
        output_dir.mkdir(parents=True, exist_ok=True)
        merged.save(str(out_path), deflate=True, garbage=3)
        total_pages = len(merged)
    finally:
        merged.close()

    return out_path, {
        "engine": "folio_pymupdf",
        "title": safe_name,
        "author": "",
        "total_pages": total_pages,
        "chapter_count": len(toc_entries),
    }
