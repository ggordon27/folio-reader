"""Markdown reading dossier, BibTeX, CSL-JSON, and Chicago 18th citation formatters."""

from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import datetime, timezone
from typing import Dict, List

from .config import HIGHLIGHT_SCHEMA
from .db import get_setting, parse_concept_tags

_LEADING_ARTICLES = {"a", "an", "the", "la", "le", "les", "der", "die", "das", "el", "los", "las"}
_FILENAME_YEAR_RE = re.compile(r"(?:^|[\s_\-(\[])((?:1[5-9]|20)\d{2})(?:[\s_\-)\].]|$)")


def companion_filename_for(book_name: str, ext: str = ".annotations.json") -> str:
    stem = re.sub(r"\.(?:epub|pdf)$", "", book_name, flags=re.IGNORECASE)
    return f"{stem}{ext}"


def resolve_pub_year(book: dict) -> str:
    """Returns authoritative publication year (explicit pub_year -> filename year -> ''). Never uses Drive modified_time."""
    yr = str(book.get("pub_year") or "").strip()
    m = re.search(r"\b(1[5-9]\d{2}|20\d{2})\b", yr)
    if m:
        return m.group(1)
    fname = str(book.get("name") or "")
    fm = _FILENAME_YEAR_RE.search(fname)
    if fm:
        return fm.group(1)
    return ""


def resolve_entry_type(book: dict) -> str:
    et = str(book.get("entry_type") or "").strip().lower()
    if et in ("book", "article", "incollection"):
        return et
    if str(book.get("pdf_category") or "").strip().lower() == "article":
        return "article"
    if (book.get("container_title") or "").strip() and not (book.get("isbn") or "").strip():
        return "article"
    return "book"


def _parse_authors(author_str: str) -> List[Dict[str, str]]:
    """Splits an author string into structured {given, family, literal} entries."""
    raw = (author_str or "").strip()
    if not raw or raw.lower() in ("unknown", "unknown author"):
        return []
    # Support semicolon-separated, " and ", or comma-separated full names
    if ";" in raw:
        parts = [p.strip() for p in raw.split(";") if p.strip()]
    elif " and " in raw or " & " in raw:
        parts = [p.strip() for p in re.split(r"\s+(?:and|&)\s+|,\s+(?=[A-Z][a-z]+\s+[A-Z])", raw) if p.strip()]
    else:
        # Distinguish "Last, First" (single author) from "First Last, First Last"
        chunks = [c.strip() for c in raw.split(",") if c.strip()]
        if len(chunks) == 2 and " " not in chunks[0] and len(chunks[1].split()) <= 2:
            parts = [f"{chunks[1]} {chunks[0]}"]
        else:
            parts = chunks

    out: List[Dict[str, str]] = []
    for p in parts:
        p = re.sub(r"\s+", " ", p).strip(" ,.")
        if not p:
            continue
        if "," in p:
            fam, giv = [x.strip() for x in p.split(",", 1)]
            out.append({"family": fam, "given": giv})
        else:
            toks = p.split()
            if len(toks) >= 2:
                out.append({"given": " ".join(toks[:-1]), "family": toks[-1]})
            else:
                out.append({"literal": p})
    return out


def make_citekey(book: dict) -> str:
    title = (book.get("title") or book.get("name") or "Untitled").strip()
    authors = _parse_authors(book.get("author") or "")
    year = resolve_pub_year(book) or "nd"
    if authors:
        first_fam = authors[0].get("family") or authors[0].get("literal") or "book"
    else:
        first_fam = "book"
    first_author = re.sub(r"[^a-z0-9]", "", first_fam.lower()) or "book"

    words = [re.sub(r"[^a-z0-9]", "", w.lower()) for w in re.split(r"[\s:/\-]+", title)]
    words = [w for w in words if w]
    title_word = next((w for w in words if w not in _LEADING_ARTICLES), words[0] if words else "work")
    return f"{first_author}{year}{title_word}" or "folio_book"


def _yaml_escape(val: str) -> str:
    s = str(val or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{s}"'


def _bib_escape(val: str) -> str:
    s = str(val or "").strip()
    for ch, rep in (("\\", "\\textbackslash "), ("&", "\\&"), ("%", "\\%"), ("#", "\\#"), ("_", "\\_"), ("$", "\\$")):
        s = s.replace(ch, rep)
    return s


def format_chicago_citation(book: dict, page: str = "", style: str = "footnote") -> str:
    """Formats a Chicago Manual of Style (18th ed.) footnote or author-date citation."""
    title = (book.get("title") or book.get("name") or "Untitled").strip()
    author = (book.get("author") or "Unknown Author").strip()
    year = resolve_pub_year(book) or "n.d."
    entry_type = resolve_entry_type(book)
    publisher = (book.get("publisher") or "").strip()
    place = (book.get("place") or "").strip()
    container = (book.get("container_title") or "").strip()
    vol = (book.get("volume") or "").strip()
    issue = (book.get("issue") or "").strip()
    pages = (book.get("pages") or "").strip()
    doi = (book.get("doi") or "").strip()

    clean_pg = re.sub(r"^(?:pp?\.?\s*)", "", str(page or "").strip(), flags=re.IGNORECASE)

    if style == "author-date":
        authors = _parse_authors(author)
        if not authors:
            surname = "Unknown"
        elif len(authors) == 1:
            surname = authors[0].get("family") or authors[0].get("literal") or author
        elif len(authors) == 2:
            s1 = authors[0].get("family") or authors[0].get("literal") or ""
            s2 = authors[1].get("family") or authors[1].get("literal") or ""
            surname = f"{s1} and {s2}"
        else:
            s1 = authors[0].get("family") or authors[0].get("literal") or ""
            surname = f"{s1} et al."
        return f"({surname} {year}, {clean_pg})" if clean_pg else f"({surname} {year})"

    # Chicago 18th notes-bibliography full note
    if entry_type == "article":
        cite = f'{author}, "{title},"'
        if container:
            cite += f" *{container}*"
        if vol:
            cite += f" {vol}"
            if issue:
                cite += f", no. {issue}"
        cite += f" ({year})"
        if clean_pg:
            cite += f": {clean_pg}"
        elif pages:
            cite += f": {pages}"
        if doi:
            cite += f", https://doi.org/{doi}"
        return cite.rstrip(".") + "."

    # Book / incollection (Chicago 18th omits place of publication by default unless specified)
    pub_parts = [p for p in (place, publisher) if p]
    pub_clause = ": ".join(pub_parts)
    paren_inner = f"{pub_clause}, {year}" if pub_clause else year
    if entry_type == "incollection" and container:
        cite = f'{author}, "{title}," in *{container}* ({paren_inner})'
    else:
        cite = f"{author}, *{title}* ({paren_inner})"
    if clean_pg:
        cite += f", {clean_pg}"
    elif pages:
        cite += f", {pages}"
    return cite.rstrip(".") + "."


def format_annotations_markdown(book: dict, annotations: list) -> str:
    title = (book.get("title") or book.get("name") or "Untitled").strip()
    author = (book.get("author") or "Unknown").strip()
    publisher = (book.get("publisher") or "").strip()
    pub_year = resolve_pub_year(book)
    entry_type = resolve_entry_type(book)
    citekey = make_citekey(book)
    exported_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    raw_tags = book.get("tags") or "[]"
    try:
        tags = json.loads(raw_tags) if isinstance(raw_tags, str) else list(raw_tags)
    except Exception:
        tags = []

    fm = [
        "---",
        f"title: {_yaml_escape(title)}",
        f"author: {_yaml_escape(author)}",
        f"citekey: {citekey}",
        f"entry_type: {entry_type}",
    ]
    if pub_year:
        fm.append(f"year: {pub_year}")
    if publisher:
        fm.append(f"publisher: {_yaml_escape(publisher)}")
    if book.get("container_title"):
        fm.append(f"container_title: {_yaml_escape(book['container_title'])}")
    if book.get("doi"):
        fm.append(f"doi: {_yaml_escape(book['doi'])}")
    if book.get("isbn"):
        fm.append(f"isbn: {_yaml_escape(book['isbn'])}")
    if tags:
        fm.append("tags: [" + ", ".join(_yaml_escape(t) for t in tags) + "]")
    if book.get("web_view_link"):
        fm.append(f"source_url: {_yaml_escape(book['web_view_link'])}")
    fm.extend([f"exported_at: {_yaml_escape(exported_iso)}", "---", ""])

    lines = fm + [
        f"# Reading Notes & Color-Coded Dossier: {title}",
        f"**Author:** {author}  ",
        f"**Citation (Chicago 18th):** {format_chicago_citation(book)}  ",
        f"**Exported:** {exported_iso}  ",
        "",
    ]

    saved_report = get_setting(f"report_{book.get('id', '')}", "").strip()
    if saved_report:
        lines.extend(
            [
                "## Synthesized Reading Report",
                "",
                saved_report,
                "",
                "---",
                "",
            ]
        )

    lines.extend(["## Highlights Organized by Analytical Category", ""])

    known_colors = set(HIGHLIGHT_SCHEMA.keys())
    for color_key, meta in HIGHLIGHT_SCHEMA.items():
        cat_items = [a for a in annotations if (a.get("color") or "yellow").lower() == color_key]
        if not cat_items:
            continue
        lines.append(f"### [{color_key.upper()}] {meta['label']} ({len(cat_items)})")
        lines.append(f"*{meta['description']}*")
        lines.append("")
        for item in cat_items:
            ch_title = item.get("chapter_title") or f"Section {item.get('chapter_index', 0) + 1}"
            pg_str = f", {item['page_number']}" if item.get("page_number") else ""
            c_tags = parse_concept_tags(item.get("tags"))
            tag_str = (" " + " ".join(f"`#{t}`" for t in c_tags)) if c_tags else ""
            lines.append(f'- **[{ch_title}{pg_str}]**{tag_str} "{item.get("selected_text", "").strip()}"')
            if item.get("note"):
                lines.append(f"  - **Reader Note:** {item['note'].strip()}")
            if item.get("gemini_response"):
                lines.append(f"  - **Gemini Insight:** {item['gemini_response'].strip()}")
        lines.append("")

    other_items = [a for a in annotations if (a.get("color") or "yellow").lower() not in known_colors]
    if other_items:
        lines.append(f"### [OTHER] Uncategorized Highlights ({len(other_items)})")
        lines.append("")
        for item in other_items:
            ch_title = item.get("chapter_title") or f"Section {item.get('chapter_index', 0) + 1}"
            pg_str = f", {item['page_number']}" if item.get("page_number") else ""
            lines.append(f'- **[{ch_title}{pg_str}]** "{item.get("selected_text", "").strip()}"')
            if item.get("note"):
                lines.append(f"  - **Reader Note:** {item['note'].strip()}")
        lines.append("")

    lines.extend(["---", "", "## Chronological Highlights by Chapter", ""])

    by_chapter: dict = {}
    for a in annotations:
        ch_title = a.get("chapter_title") or f"Chapter {a.get('chapter_index', 0) + 1}"
        by_chapter.setdefault(ch_title, []).append(a)

    for ch_title, items in by_chapter.items():
        lines.append(f"### {ch_title}")
        lines.append("")
        for item in items:
            c_key = (item.get("color") or "yellow").lower()
            c_meta = HIGHLIGHT_SCHEMA.get(c_key, {"short": c_key.upper()})
            pg_badge = f" ({item['page_number']})" if item.get("page_number") else ""
            lines.append(f'> **[{c_key.upper()} — {c_meta["short"]}{pg_badge}]** "{item.get("selected_text", "").strip()}"')
            lines.append("")
            if item.get("note"):
                lines.append(f"**Note:** {item['note'].strip()}")
                lines.append("")
            if item.get("gemini_response"):
                lines.append(f"**Gemini Insight:**\n{item['gemini_response'].strip()}")
                lines.append("")
            lines.append("---")
            lines.append("")
    return "\n".join(lines)


def format_bibtex(book: dict) -> str:
    """Generates a clean BibTeX entry (@book, @article, or @incollection) from rich metadata."""
    title = (book.get("title") or book.get("name") or "Untitled").strip()
    author = (book.get("author") or "Unknown").strip()
    publisher = (book.get("publisher") or "").strip()
    year = resolve_pub_year(book)
    entry_type = resolve_entry_type(book)
    cite_key = make_citekey(book)

    authors = _parse_authors(author)
    if authors:
        bib_authors = " and ".join(
            f"{a['family']}, {a['given']}" if ("family" in a and a.get("given")) else (a.get("family") or a.get("literal") or "")
            for a in authors
        )
    else:
        bib_authors = author

    lines = [
        f"@{entry_type}{{{cite_key},",
        f"  title = {{{{{_bib_escape(title)}}}}},",
        f"  author = {{{_bib_escape(bib_authors)}}},",
    ]
    container = (book.get("container_title") or "").strip()
    if entry_type == "article" and container:
        lines.append(f"  journal = {{{_bib_escape(container)}}},")
    elif entry_type == "incollection" and container:
        lines.append(f"  booktitle = {{{_bib_escape(container)}}},")
    if book.get("volume"):
        lines.append(f"  volume = {{{_bib_escape(book['volume'])}}},")
    if book.get("issue"):
        lines.append(f"  number = {{{_bib_escape(book['issue'])}}},")
    if book.get("pages"):
        lines.append(f"  pages = {{{_bib_escape(book['pages'])}}},")
    if publisher:
        lines.append(f"  publisher = {{{_bib_escape(publisher)}}},")
    if book.get("place"):
        lines.append(f"  address = {{{_bib_escape(book['place'])}}},")
    if book.get("edition"):
        lines.append(f"  edition = {{{_bib_escape(book['edition'])}}},")
    if year:
        lines.append(f"  year = {{{year}}},")
    if book.get("doi"):
        lines.append(f"  doi = {{{book['doi'].strip()}}},")
    if book.get("isbn"):
        lines.append(f"  isbn = {{{book['isbn'].strip()}}},")
    if book.get("web_view_link"):
        lines.append(f"  url = {{{book['web_view_link']}}},")
    lines.append("}")
    return "\n".join(lines) + "\n"


def format_csl_json(book: dict) -> str:
    """Generates a Zotero/Pandoc-compatible CSL-JSON array for the book/article."""
    entry_type = resolve_entry_type(book)
    csl_type = {
        "article": "article-journal",
        "incollection": "chapter",
        "book": "book",
    }.get(entry_type, "book")

    item: dict = {
        "id": make_citekey(book),
        "type": csl_type,
        "title": (book.get("title") or book.get("name") or "Untitled").strip(),
    }
    authors = _parse_authors(book.get("author") or "")
    if authors:
        item["author"] = authors
    year = resolve_pub_year(book)
    if year and year.isdigit():
        item["issued"] = {"date-parts": [[int(year)]]}
    if book.get("publisher"):
        item["publisher"] = book["publisher"].strip()
    if book.get("place"):
        item["publisher-place"] = book["place"].strip()
    if book.get("edition"):
        item["edition"] = book["edition"].strip()
    if book.get("container_title"):
        item["container-title"] = book["container_title"].strip()
    if book.get("volume"):
        item["volume"] = book["volume"].strip()
    if book.get("issue"):
        item["issue"] = book["issue"].strip()
    if book.get("pages"):
        item["page"] = book["pages"].strip()
    if book.get("doi"):
        item["DOI"] = book["doi"].strip()
    if book.get("isbn"):
        item["ISBN"] = book["isbn"].strip()
    if book.get("web_view_link"):
        item["URL"] = book["web_view_link"].strip()

    return json.dumps([item], indent=2, ensure_ascii=False) + "\n"


def format_concept_ledger_markdown(concept: str, entries: List[dict]) -> str:
    """Formats all cross-library highlights tagged with `#concept` into a Markdown Theory/Concept Note."""
    exported_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "---",
        f"concept: {_yaml_escape(concept)}",
        f"entry_count: {len(entries)}",
        f"exported_at: {_yaml_escape(exported_iso)}",
        "---",
        "",
        f"# Concept Ledger: #{concept}",
        f"*Compiled from {len(entries)} highlight(s) across your Folio library ({exported_iso}).*",
        "",
    ]
    for color_key, meta in HIGHLIGHT_SCHEMA.items():
        group = [e for e in entries if (e.get("color") or "yellow").lower() == color_key]
        if not group:
            continue
        lines.append(f"## [{color_key.upper()}] {meta['label']} ({len(group)})")
        lines.append("")
        for e in group:
            cite = e.get("chicago_citation") or format_chicago_citation(e, page=e.get("page_number") or "")
            lines.append(f'> "{(e.get("selected_text") or "").strip()}"')
            lines.append(f">— {cite}")
            if e.get("note"):
                lines.append(f"- **Note:** {e['note'].strip()}")
            lines.append("")
    return "\n".join(lines)


def build_project_export_zip(
    project: dict,
    books: List[dict],
    annotations_by_book: Dict[str, List[dict]],
    memos: List[dict],
) -> bytes:
    """Builds a self-contained Research Project ZIP (README, references.bib, references.csl.json, source notes, memos)."""
    buf = io.BytesIO()
    exported_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        bib_entries = []
        csl_items = []
        concept_map: Dict[str, List[str]] = {}
        source_rows = []
        used_keys = set()

        for b in books:
            ck = make_citekey(b)
            orig_ck = ck
            suffix = 2
            while ck in used_keys:
                ck = f"{orig_ck}_{suffix}"
                suffix += 1
            used_keys.add(ck)

            anns = annotations_by_book.get(b["id"], [])
            bib_entries.append(format_bibtex(b).strip())
            try:
                csl_items.extend(json.loads(format_csl_json(b)))
            except Exception:
                pass
            md = format_annotations_markdown(b, anns)
            zf.writestr(f"sources/{ck} - Notes.md", md.encode("utf-8"))
            source_rows.append(
                f"| `{ck}` | {format_chicago_citation(b)} | {len(anns)} |"
            )
            for a in anns:
                for t in parse_concept_tags(a.get("tags")):
                    loc = a.get("page_number") or a.get("chapter_title") or ""
                    concept_map.setdefault(t, []).append(
                        f'- **[{ck}{", " + loc if loc else ""}]** ({(a.get("color") or "yellow").upper()}): "{(a.get("selected_text") or "").strip()[:240]}"'
                    )

        memo_links = []
        for idx, m in enumerate(memos, 1):
            safe_t = re.sub(r"[^A-Za-z0-9._ -]+", "_", (m.get("title") or f"Memo {idx}")).strip()[:64] or f"Memo_{idx}"
            m_path = f"memos/{idx:02d} - {safe_t}.md"
            m_md = (
                f"---\ntitle: {_yaml_escape(m.get('title') or safe_t)}\n"
                f"memo_type: {_yaml_escape(m.get('memo_type') or 'comparison')}\n"
                f"created_at: {_yaml_escape(m.get('created_at') or '')}\n---\n\n"
                f"# {m.get('title') or safe_t}\n\n"
                f"{(m.get('content') or '').strip()}\n"
            )
            zf.writestr(m_path, m_md.encode("utf-8"))
            memo_links.append(f"- [{m.get('title') or safe_t}]({m_path}) (*{m.get('memo_type') or 'memo'}*)")

        readme_lines = [
            f"# Research Dossier: {project.get('name') or 'Untitled Project'}",
            f"*Exported from Folio on {exported_iso}*",
            "",
        ]
        if project.get("description"):
            readme_lines.extend([project["description"].strip(), ""])
        readme_lines.extend(
            [
                f"## Sources ({len(books)})",
                "",
                "| Citekey | Citation (Chicago 18th) | Highlights |",
                "|---|---|---|",
                *source_rows,
                "",
            ]
        )
        if memo_links:
            readme_lines.extend(["## Saved Comparisons & Memos", "", *memo_links, ""])
        if concept_map:
            readme_lines.extend(["## Concept Index", ""])
            for concept in sorted(concept_map.keys()):
                readme_lines.append(f"### #{concept} ({len(concept_map[concept])})")
                readme_lines.extend(concept_map[concept])
                readme_lines.append("")

        zf.writestr("README.md", "\n".join(readme_lines).encode("utf-8"))
        zf.writestr("references.bib", ("\n\n".join(bib_entries) + "\n").encode("utf-8"))
        zf.writestr("references.csl.json", (json.dumps(csl_items, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))

    return buf.getvalue()
