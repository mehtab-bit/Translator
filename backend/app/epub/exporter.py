from __future__ import annotations

import json
import posixpath
import re
import urllib.parse
import uuid
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any
from lxml import etree

from app.config import EXPORTS_DIR
from app.db import Database
from app.epub.inline_tags import restore_inline_html
from app.epub.parser import local_tag, parse_xhtml_bytes, resolve_node_path
from app.epub.typography import (
    DEFAULT_HEADING_FORMAT,
    apply_typography,
    format_chapter_title,
)

_TAGMAP_PREFIX_RE = re.compile(r"^<!--TAGMAP:(\{.*?\})-->")
_SAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

# One standard centered ornament for every scene break (section 11).
SCENE_BREAK_HTML = '<p class="scene-break">⁂</p>'


@dataclass(frozen=True)
class ExportStyle:
    """Export-time formatting inputs that must not be stored in the text."""

    protected: tuple[str, ...] = ()
    heading_pattern: str = DEFAULT_HEADING_FORMAT


def _book_heading_pattern(book: Any) -> str:
    try:
        settings = json.loads(book["settings_json"] or "{}")
    except (TypeError, ValueError):
        return DEFAULT_HEADING_FORMAT
    pattern = settings.get("heading_format")
    if isinstance(pattern, str) and "{n}" in pattern:
        return pattern
    return DEFAULT_HEADING_FORMAT

HORIZONTAL_OVERRIDE_CSS = """
html, body {
    writing-mode: horizontal-tb !important;
    -webkit-writing-mode: horizontal-tb !important;
    -epub-writing-mode: horizontal-tb !important;
    direction: ltr !important;
}
"""


def _safe_stem(name: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", name).strip(" ._")
    return cleaned[:100] or "translated_book"


def _extract_tag_map(raw_html: str) -> dict[str, dict[str, str]]:
    m = _TAGMAP_PREFIX_RE.match(raw_html)
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return {}


def _set_element_inner_xhtml(elem: etree._Element, inner_xhtml: str) -> None:
    """Replace all text and child elements of elem with parsed XHTML fragment."""
    for child in list(elem):
        elem.remove(child)
    elem.text = None
    try:
        wrapper = etree.fromstring(f"<span>{inner_xhtml}</span>")
        elem.text = wrapper.text
        for child in wrapper:
            elem.append(child)
    except etree.XMLSyntaxError:
        elem.text = re.sub(r"<[^>]+>", "", inner_xhtml)


def _resolve_zip_path(base_dir: str, href: str) -> str:
    clean_href = urllib.parse.unquote(href.split("#", 1)[0]).strip()
    if not clean_href:
        return ""
    joined = posixpath.join(base_dir, clean_href) if base_dir else clean_href
    return posixpath.normpath(joined).lstrip("./")


def export_book_epub(
    db: Database,
    book_id: int,
    mode: str = "preserve",
    include_untranslated: bool = True,
    output_dir: Path | None = None,
    chapter_from: int | None = None,
    chapter_to: int | None = None,
    error_placeholder: str | None = None,
    out_path: Path | None = None,
) -> Path:
    """
    Export a book from SQLite to an English EPUB.
    mode='preserve' -> Mode A (Structure-Preserving In-Place DOM Patch)
    mode='clean'    -> Mode B (Clean Reflowable EPUB 3)

    ``chapter_from``/``chapter_to`` are 1-based chapter indexes. Range exports
    are only supported in clean mode: preserve mode patches the original EPUB
    DOM, which has no notion of a chapter subset.
    """
    if (chapter_from is not None or chapter_to is not None) and mode != "clean":
        raise ValueError("Range export is only supported in clean mode")
    if chapter_from is not None and chapter_to is not None and chapter_from > chapter_to:
        raise ValueError("chapter_from must be <= chapter_to")

    out_dir = output_dir or EXPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    with db.read_conn() as conn:
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book:
            raise ValueError(f"Book {book_id} not found")
        chapters = conn.execute(
            "SELECT * FROM chapters WHERE book_id = ? ORDER BY chapter_index ASC",
            (book_id,),
        ).fetchall()
        if chapter_from is not None or chapter_to is not None:
            lo = chapter_from if chapter_from is not None else -10**9
            hi = chapter_to if chapter_to is not None else 10**9
            chapters = [c for c in chapters if lo <= c["chapter_index"] <= hi]
            chapter_ids = [c["id"] for c in chapters]
            if not chapter_ids:
                raise ValueError("No chapters in the requested range")
            placeholders = ",".join("?" for _ in chapter_ids)
            paras = conn.execute(
                f"""
                SELECT * FROM paragraphs
                WHERE chapter_id IN ({placeholders})
                ORDER BY chapter_id ASC, para_index ASC
                """,
                chapter_ids,
            ).fetchall()
        else:
            paras = conn.execute(
                "SELECT * FROM paragraphs WHERE book_id = ? ORDER BY chapter_id ASC, para_index ASC",
                (book_id,),
            ).fetchall()
        protected_terms = tuple(
            row["en_term"]
            for row in conn.execute(
                """
                SELECT en_term FROM glossary
                WHERE book_id = ? AND en_term IS NOT NULL AND TRIM(en_term) != ''
                """,
                (book_id,),
            ).fetchall()
        )

    style = ExportStyle(
        protected=protected_terms,
        heading_pattern=_book_heading_pattern(book),
    )

    base_title = book["title_en"] or book["title_src"] or f"book_{book_id}"
    suffix = "preserved" if mode == "preserve" else "clean"
    if out_path is None:
        out_path = out_dir / f"{_safe_stem(base_title)}_{book_id}_{suffix}.epub"

    if mode == "clean":
        return _export_clean_epub3(
            book, chapters, paras, out_path, include_untranslated, error_placeholder, style
        )
    return _export_structure_preserving(
        book, chapters, paras, out_path, include_untranslated, style
    )


def _export_structure_preserving(
    book: Any,
    chapters: list[Any],
    paras: list[Any],
    out_path: Path,
    include_untranslated: bool,
    style: ExportStyle | None = None,
) -> Path:
    style = style or ExportStyle()
    src_epub = Path(book["epub_path"])
    if not src_epub.exists():
        raise FileNotFoundError(f"Source EPUB missing: {src_epub}")

    # Group paragraphs by spine_href -> node_xpath -> list[row]
    by_spine: dict[str, dict[str, list[Any]]] = defaultdict(lambda: defaultdict(list))
    for p in paras:
        by_spine[p["spine_href"]][p["node_xpath"]].append(p)

    # Map spine_href -> first translated chapter title for TOC patching
    chapter_title_by_href: dict[str, str] = {}
    chapter_by_href: dict[str, Any] = {}
    for ch in chapters:
        t = ch["title_en"] or ch["title_src"]
        if ch["spine_href"] not in chapter_title_by_href:
            chapter_by_href[ch["spine_href"]] = ch
            chapter_title_by_href[ch["spine_href"]] = format_chapter_title(
                ch["chapter_index"], t, style.heading_pattern
            )

    opf_path = book["opf_path"]
    opf_dir = posixpath.dirname(opf_path)
    force_horizontal = bool(book["is_rtl"]) or book["source_lang"] == "ja"

    with zipfile.ZipFile(src_epub, "r") as zin, zipfile.ZipFile(out_path, "w") as zout:
        # Always write mimetype first and uncompressed per EPUB spec
        zout.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)

        # Inspect OPF to locate nav/ncx and patch metadata
        opf_bytes = zin.read(opf_path)
        xml_parser = etree.XMLParser(recover=True, resolve_entities=False)
        opf_root = etree.fromstring(opf_bytes, parser=xml_parser)

        nav_paths: set[str] = set()
        ncx_paths: set[str] = set()
        for el in opf_root.iter():
            tag = local_tag(el)
            if tag == "language":
                el.text = "en"
            elif tag == "title" and book["title_en"]:
                el.text = book["title_en"]
            elif tag == "creator" and book["author_en"]:
                el.text = book["author_en"]
            elif tag == "spine" and force_horizontal:
                if el.get("page-progression-direction"):
                    el.set("page-progression-direction", "ltr")
            elif tag == "item" and el.get("href"):
                resolved = _resolve_zip_path(opf_dir, el.get("href", ""))
                if "nav" in el.get("properties", "").split():
                    nav_paths.add(resolved)
                if el.get("media-type") == "application/x-dtbncx+xml":
                    ncx_paths.add(resolved)

        patched_opf = etree.tostring(opf_root, encoding="utf-8", xml_declaration=True)

        for item in zin.infolist():
            name = item.filename
            if name == "mimetype":
                continue
            if name == opf_path:
                zout.writestr(name, patched_opf, compress_type=zipfile.ZIP_DEFLATED)
                continue

            raw = zin.read(name)

            # Patch EPUB 3 nav.xhtml TOC labels
            if name in nav_paths:
                try:
                    nav_root = parse_xhtml_bytes(raw)
                    nav_dir = posixpath.dirname(name)
                    for a in nav_root.iter():
                        if local_tag(a) == "a" and a.get("href"):
                            target = _resolve_zip_path(nav_dir, a.get("href", ""))
                            if target in chapter_title_by_href:
                                _set_element_inner_xhtml(a, escape(chapter_title_by_href[target]))
                    raw = etree.tostring(nav_root, encoding="utf-8", xml_declaration=True)
                except Exception:
                    pass
                zout.writestr(name, raw, compress_type=zipfile.ZIP_DEFLATED)
                continue

            # Patch EPUB 2 toc.ncx labels
            if name in ncx_paths:
                try:
                    ncx_root = etree.fromstring(raw, parser=xml_parser)
                    ncx_dir = posixpath.dirname(name)
                    for np_el in ncx_root.iter():
                        if local_tag(np_el) == "navpoint":
                            src_href = ""
                            text_el = None
                            for child in np_el:
                                ct = local_tag(child)
                                if ct == "content" and child.get("src"):
                                    src_href = _resolve_zip_path(ncx_dir, child.get("src", ""))
                                elif ct == "navlabel":
                                    for sub in child:
                                        if local_tag(sub) == "text":
                                            text_el = sub
                            if src_href in chapter_title_by_href and text_el is not None:
                                text_el.text = chapter_title_by_href[src_href]
                    raw = etree.tostring(ncx_root, encoding="utf-8", xml_declaration=True)
                except Exception:
                    pass
                zout.writestr(name, raw, compress_type=zipfile.ZIP_DEFLATED)
                continue

            # Patch translated spine XHTML files
            if name in by_spine:
                doc_root = parse_xhtml_bytes(raw)
                node_groups = by_spine[name]
                heading_seen = False

                for node_path, rows in node_groups.items():
                    target_el = resolve_node_path(doc_root, node_path)
                    if target_el is None:
                        continue
                    rows.sort(key=lambda r: r["sub_index"])

                    if len(rows) == 1:
                        row = rows[0]
                        txt = Database.effective_translation(row)
                        if txt is None:
                            if include_untranslated:
                                continue
                            txt = ""
                        if txt == "" and row["status"] in ("skipped", "suppressed"):
                            # Remove filtered/suppressed element cleanly
                            parent = target_el.getparent()
                            if parent is not None:
                                parent.remove(target_el)
                            continue
                        if not heading_seen and (row["block_class"] or "") == "heading":
                            heading_seen = True
                            chapter = chapter_by_href.get(name)
                            txt = format_chapter_title(
                                chapter["chapter_index"] if chapter else None,
                                txt or (chapter["title_en"] if chapter else None),
                                style.heading_pattern,
                            )
                        else:
                            txt = apply_typography(txt, protect=style.protected) or ""
                        inner = restore_inline_html(txt, _extract_tag_map(row["raw_html"]))
                        _set_element_inner_xhtml(target_el, inner)
                    else:
                        # Container was split by <br>; rebuild cleanly as <p> lines inside target_el
                        for c in list(target_el):
                            target_el.remove(c)
                        target_el.text = None
                        for row in rows:
                            txt = Database.effective_translation(row)
                            if txt is None:
                                txt = row["src_text"] if include_untranslated else ""
                            if txt == "" and row["status"] in ("skipped", "suppressed"):
                                continue
                            txt = apply_typography(txt, protect=style.protected) or ""
                            p_el = etree.SubElement(target_el, "p")
                            inner = restore_inline_html(txt, _extract_tag_map(row["raw_html"]))
                            _set_element_inner_xhtml(p_el, inner)

                if force_horizontal:
                    head = next((el for el in doc_root.iter() if local_tag(el) == "head"), None)
                    if head is not None:
                        style_el = etree.SubElement(head, "style", type="text/css")
                        style_el.text = HORIZONTAL_OVERRIDE_CSS

                patched_xhtml = etree.tostring(doc_root, encoding="utf-8", xml_declaration=True)
                zout.writestr(name, patched_xhtml, compress_type=zipfile.ZIP_DEFLATED)
            else:
                zout.writestr(name, raw, compress_type=zipfile.ZIP_DEFLATED)

    return out_path


CLEAN_NOVEL_CSS = """
body {
    font-family: Georgia, "Times New Roman", serif;
    line-height: 1.65;
    margin: 5% 6%;
    writing-mode: horizontal-tb;
    direction: ltr;
}
h1, h2 {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    line-height: 1.3;
    margin-top: 1.2em;
    margin-bottom: 0.8em;
}
p {
    margin: 0 0 0.9em 0;
    text-indent: 1.4em;
}
p.divider {
    text-align: center;
    text-indent: 0;
    margin: 1.5em 0;
    opacity: 0.7;
}
p.scene-break {
    text-align: center;
    text-indent: 0;
    margin: 1.6em 0;
    letter-spacing: 0.5em;
    opacity: 0.75;
}
"""


def _export_clean_epub3(
    book: Any,
    chapters: list[Any],
    paras: list[Any],
    out_path: Path,
    include_untranslated: bool,
    error_placeholder: str | None = None,
    style: ExportStyle | None = None,
) -> Path:
    style = style or ExportStyle()
    paras_by_ch: dict[int, list[Any]] = defaultdict(list)
    for p in paras:
        paras_by_ch[p["chapter_id"]].append(p)

    title = book["title_en"] or book["title_src"] or "Translated Novel"
    author = book["author_en"] or book["author_src"] or "Unknown"
    book_uuid = f"urn:uuid:{uuid.uuid4()}"

    # Extract cover image if present in original EPUB
    cover_bytes: bytes | None = None
    cover_ext = "jpg"
    cover_mime = "image/jpeg"
    src_epub = Path(book["epub_path"])
    if src_epub.exists():
        try:
            with zipfile.ZipFile(src_epub, "r") as zin:
                for n in zin.namelist():
                    nl = n.lower()
                    if "cover" in nl and nl.endswith((".jpg", ".jpeg", ".png", ".webp")):
                        cover_bytes = zin.read(n)
                        if nl.endswith(".png"):
                            cover_ext, cover_mime = "png", "image/png"
                        elif nl.endswith(".webp"):
                            cover_ext, cover_mime = "webp", "image/webp"
                        break
        except Exception:
            pass

    selected_chapters: list[tuple[Any, str, list[str]]] = []
    for ch in chapters:
        ch_paras = paras_by_ch.get(ch["id"], [])
        heading_rows = [p for p in ch_paras if (p["block_class"] or "") == "heading"]
        heading_ids = {p["id"] for p in heading_rows}

        # A chapter heading is rendered once, as <h2>; the matching heading
        # paragraph is not repeated in the body. The chapter's own translated
        # title wins over the paragraph text.
        title_text = ch["title_en"] or ch["title_src"]
        if not ch["title_en"] and heading_rows:
            first = heading_rows[0]
            translated = Database.effective_translation(first)
            if translated and first["status"] not in ("skipped", "suppressed"):
                title_text = translated
        display_title = format_chapter_title(
            ch["chapter_index"], title_text, style.heading_pattern
        )

        rendered_ps: list[str] = []
        has_translated = False
        last_was_break = False
        for p in ch_paras:
            if p["id"] in heading_ids:
                continue
            block_class = p["block_class"] or "body"
            if block_class == "scene_break" and p["status"] in ("skipped", "suppressed"):
                if not last_was_break:
                    rendered_ps.append(SCENE_BREAK_HTML)
                    last_was_break = True
                continue
            txt = Database.effective_translation(p)
            if txt is None and p["status"] in ("skipped", "suppressed"):
                # Suppressed watermarks/dividers never surface in an export,
                # even when untranslated text is allowed.
                continue
            if txt is not None and p["status"] not in ("skipped", "suppressed"):
                has_translated = True
            if txt is None:
                if p["status"] == "error" and error_placeholder is not None:
                    txt = error_placeholder
                elif not include_untranslated:
                    continue
                else:
                    txt = p["src_text"]
            txt = apply_typography(txt, protect=style.protected) or ""
            if not txt.strip():
                continue
            last_was_break = False
            inner = restore_inline_html(txt, _extract_tag_map(p["raw_html"]))
            rendered_ps.append(f"<p>{inner}</p>")

        if rendered_ps and (has_translated or include_untranslated):
            selected_chapters.append((ch, display_title, rendered_ps))

    with zipfile.ZipFile(out_path, "w") as zout:
        zout.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zout.writestr(
            "META-INF/container.xml",
            (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="OEBPS/package.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles></container>'
            ).encode("utf-8"),
            compress_type=zipfile.ZIP_DEFLATED,
        )
        zout.writestr("OEBPS/styles/novel.css", CLEAN_NOVEL_CSS.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

        manifest_lines = [
            '<item id="css" href="styles/novel.css" media-type="text/css"/>',
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        ]
        spine_lines: list[str] = []
        nav_lis: list[str] = []
        ncx_points: list[str] = []

        if cover_bytes:
            cover_href = f"images/cover.{cover_ext}"
            zout.writestr(f"OEBPS/{cover_href}", cover_bytes, compress_type=zipfile.ZIP_DEFLATED)
            manifest_lines.append(
                f'<item id="cover-img" href="{cover_href}" media-type="{cover_mime}" properties="cover-image"/>'
            )

        for idx, (ch, ch_title, rendered_ps) in enumerate(selected_chapters, start=1):
            ch_file = f"text/ch_{idx:04d}.xhtml"
            body_html = "\n".join(rendered_ps)
            xhtml = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<!DOCTYPE html>\n'
                '<html xmlns="http://www.w3.org/1999/xhtml" lang="en" xml:lang="en">\n'
                '<head>\n'
                f'  <title>{escape(ch_title)}</title>\n'
                '  <link rel="stylesheet" type="text/css" href="../styles/novel.css"/>\n'
                '</head>\n'
                '<body>\n'
                f'  <h2>{escape(ch_title)}</h2>\n'
                f'  {body_html}\n'
                '</body>\n'
                '</html>\n'
            )
            zout.writestr(f"OEBPS/{ch_file}", xhtml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
            manifest_lines.append(f'<item id="ch{idx}" href="{ch_file}" media-type="application/xhtml+xml"/>')
            spine_lines.append(f'<itemref idref="ch{idx}"/>')
            nav_lis.append(f'<li><a href="{ch_file}">{escape(ch_title)}</a></li>')
            ncx_points.append(
                f'<navPoint id="np-{idx}" playOrder="{idx}">'
                f'<navLabel><text>{escape(ch_title)}</text></navLabel>'
                f'<content src="{ch_file}"/></navPoint>'
            )

        nav_xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="en">\n'
            '<head><title>Table of Contents</title></head>\n'
            '<body><nav epub:type="toc" id="toc"><h1>Contents</h1><ol>\n'
            + "\n".join(nav_lis)
            + "\n</ol></nav></body></html>"
        )
        zout.writestr("OEBPS/nav.xhtml", nav_xhtml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

        toc_ncx = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
            f'<head><meta name="dtb:uid" content="{escape(book_uuid)}"/></head>\n'
            f'<docTitle><text>{escape(title)}</text></docTitle>\n'
            '<navMap>\n' + "\n".join(ncx_points) + '\n</navMap></ncx>'
        )
        zout.writestr("OEBPS/toc.ncx", toc_ncx.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

        opf_xml = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">\n'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
            f'  <dc:identifier id="uid">{escape(book_uuid)}</dc:identifier>\n'
            f'  <dc:title>{escape(title)}</dc:title>\n'
            f'  <dc:creator>{escape(author)}</dc:creator>\n'
            '  <dc:language>en</dc:language>\n'
            '</metadata>\n'
            '<manifest>\n  ' + "\n  ".join(manifest_lines) + '\n</manifest>\n'
            '<spine toc="ncx" page-progression-direction="ltr">\n  ' + "\n  ".join(spine_lines) + '\n</spine>\n'
            '</package>'
        )
        zout.writestr("OEBPS/package.opf", opf_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

    return out_path
