from __future__ import annotations

import copy
import json
import posixpath
import re
import urllib.parse
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from lxml import etree, html as lxml_html

from app.db import Database
from app.epub.classify import (
    classify_block,
    detect_repetition,
    normalize_source,
    position_bucket,
    text_hash,
)
from app.epub.cleanup import log_summary as log_cleanup_summary
from app.epub.inline_tags import extract_ruby_and_inline
from app.epub.normalizer import (
    detect_cjk_language,
    is_chapter_heading_text,
    is_mostly_watermark,
    is_ornamental_divider,
    is_watermark_line,
    normalize_whitespace,
)

BLOCK_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "blockquote", "figcaption", "dt", "dd"}
HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
CONTAINER_TAGS = {"div", "section", "article", "main", "aside", "header", "footer", "body"}
SKIP_TAGS = {"script", "style", "noscript", "svg", "head", "meta", "link", "title"}


def local_tag(elem: etree._Element) -> str:
    tag = elem.tag
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


def decode_bytes_safe(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "shift_jis", "cp932", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_xhtml_bytes(raw: bytes) -> etree._Element:
    """Deterministic XML-first recovery parser shared by parser and exporter."""
    parser = etree.XMLParser(recover=True, resolve_entities=False, remove_comments=False)
    try:
        root = etree.fromstring(raw, parser=parser)
        if root is not None and any(local_tag(el) == "body" for el in root.iter()):
            return root
    except Exception:
        pass
    text = decode_bytes_safe(raw)
    return lxml_html.fromstring(text)


def compute_node_path(root: etree._Element, target: etree._Element) -> str:
    """Return deterministic integer child-index path from root, e.g. 'idx:1/0/3'."""
    indices: list[str] = []
    cur = target
    while cur is not root:
        parent = cur.getparent()
        if parent is None:
            break
        indices.append(str(list(parent).index(cur)))
        cur = parent
    indices.reverse()
    return "idx:" + "/".join(indices)


def resolve_node_path(root: etree._Element, node_path: str) -> etree._Element | None:
    if not node_path.startswith("idx:"):
        return None
    raw_idx = node_path[4:]
    if not raw_idx:
        return root
    cur = root
    for part in raw_idx.split("/"):
        i = int(part)
        if i < 0 or i >= len(cur):
            return None
        cur = cur[i]
    return cur


def _has_nested_block(elem: etree._Element) -> bool:
    for child in elem:
        ctag = local_tag(child)
        if ctag in BLOCK_TAGS or ctag in {"div", "section", "article", "table", "ul", "ol"}:
            return True
        if _has_nested_block(child):
            return True
    return False


def _split_element_by_br(elem: etree._Element) -> list[tuple[str, list[tuple[str, str]], dict[str, dict[str, str]]]]:
    """
    If elem contains <br> splitting multiple prose lines, split into sub-elements
    and run extract_ruby_and_inline on each segment.
    """
    has_br = any(local_tag(c) == "br" for c in elem.iter())
    if not has_br:
        ext = extract_ruby_and_inline(elem)
        return [(ext.clean_text, ext.ruby_pairs, ext.tag_map)]

    # Build virtual <p> buckets split by direct/nested <br>
    buckets: list[etree._Element] = [etree.Element("p")]
    if elem.text:
        buckets[-1].text = elem.text

    def _append_clone(target: etree._Element, node: etree._Element) -> None:
        target.append(copy.deepcopy(node))

    def _append_text(target: etree._Element, txt: str) -> None:
        if not txt:
            return
        if len(target) == 0:
            target.text = (target.text or "") + txt
        else:
            last = target[-1]
            last.tail = (last.tail or "") + txt

    for child in elem:
        if local_tag(child) == "br":
            buckets.append(etree.Element("p"))
            if child.tail:
                _append_text(buckets[-1], child.tail)
        else:
            # Check if child itself wraps <br>
            if any(local_tag(sub) == "br" for sub in child.iter()):
                text_parts = "".join(child.itertext()).split("\n")
                for idx, part in enumerate(text_parts):
                    if idx > 0:
                        buckets.append(etree.Element("p"))
                    _append_text(buckets[-1], part)
                if child.tail:
                    _append_text(buckets[-1], child.tail)
            else:
                _append_clone(buckets[-1], child)

    results: list[tuple[str, list[tuple[str, str]], dict[str, dict[str, str]]]] = []
    for bucket in buckets:
        ext = extract_ruby_and_inline(bucket)
        if ext.clean_text:
            results.append((ext.clean_text, ext.ruby_pairs, ext.tag_map))
    return results


@dataclass
class ExtractedBlock:
    spine_href: str
    node_path: str
    sub_index: int
    tag_name: str
    is_heading: bool
    raw_html: str
    src_text: str
    src_clean_text: str
    ruby_pairs: list[tuple[str, str]] = field(default_factory=list)
    tag_map: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class ParsedEpub:
    title_src: str
    author_src: str
    source_lang: str
    opf_path: str
    is_rtl: bool
    spine_hrefs: list[str]
    toc_titles: dict[str, str]
    blocks: list[ExtractedBlock]


def _resolve_zip_path(base_dir: str, href: str) -> str:
    clean_href = urllib.parse.unquote(href.split("#", 1)[0]).strip()
    if not clean_href:
        return ""
    joined = posixpath.join(base_dir, clean_href) if base_dir else clean_href
    return posixpath.normpath(joined).lstrip("./")


def _extract_toc_titles(zf: zipfile.ZipFile, opf_dir: str, manifest_items: dict[str, dict[str, str]], spine_el: etree._Element | None) -> dict[str, str]:
    toc_map: dict[str, str] = {}
    parser = etree.XMLParser(recover=True, resolve_entities=False)

    # Try EPUB 3 nav.xhtml first
    for item in manifest_items.values():
        props = item.get("properties", "").split()
        if "nav" in props:
            nav_path = _resolve_zip_path(opf_dir, item["href"])
            if nav_path in zf.namelist():
                try:
                    nav_root = etree.fromstring(zf.read(nav_path), parser=parser)
                    nav_dir = posixpath.dirname(nav_path)
                    for nav in nav_root.iter():
                        if local_tag(nav) == "nav":
                            epub_type = next((v for k, v in nav.attrib.items() if k.endswith("type")), "")
                            if not epub_type or "toc" in epub_type:
                                for a in nav.iter():
                                    if local_tag(a) == "a" and a.get("href"):
                                        target = _resolve_zip_path(nav_dir, a.get("href", ""))
                                        label = normalize_whitespace("".join(a.itertext()))
                                        if target and label and target not in toc_map:
                                            toc_map[target] = label
                except Exception:
                    pass

    # Fill gaps from EPUB 2 toc.ncx
    ncx_id = spine_el.get("toc") if spine_el is not None else None
    ncx_item = manifest_items.get(ncx_id) if ncx_id else None
    if not ncx_item:
        ncx_item = next(
            (v for v in manifest_items.values() if v.get("media-type") == "application/x-dtbncx+xml"),
            None,
        )
    if ncx_item:
        ncx_path = _resolve_zip_path(opf_dir, ncx_item["href"])
        if ncx_path in zf.namelist():
            try:
                ncx_root = etree.fromstring(zf.read(ncx_path), parser=parser)
                ncx_dir = posixpath.dirname(ncx_path)
                for np_el in ncx_root.iter():
                    if local_tag(np_el) == "navpoint":
                        label_txt = ""
                        src_href = ""
                        for child in np_el:
                            ct = local_tag(child)
                            if ct == "navlabel":
                                label_txt = normalize_whitespace("".join(child.itertext()))
                            elif ct == "content" and child.get("src"):
                                src_href = _resolve_zip_path(ncx_dir, child.get("src", ""))
                        if src_href and label_txt and src_href not in toc_map:
                            toc_map[src_href] = label_txt
            except Exception:
                pass

    return toc_map


def parse_epub_file(epub_path: Path, lang_override: str | None = None) -> ParsedEpub:
    with zipfile.ZipFile(epub_path, "r") as zf:
        names = set(zf.namelist())
        xml_parser = etree.XMLParser(recover=True, resolve_entities=False)

        # 1. Locate OPF via META-INF/container.xml
        opf_path = ""
        if "META-INF/container.xml" in names:
            c_root = etree.fromstring(zf.read("META-INF/container.xml"), parser=xml_parser)
            for el in c_root.iter():
                if local_tag(el) == "rootfile" and el.get("full-path"):
                    opf_path = el.get("full-path", "").lstrip("./")
                    break
        if not opf_path:
            opf_path = next((n for n in names if n.lower().endswith(".opf")), "")
        if not opf_path or opf_path not in names:
            raise ValueError(f"Could not locate .opf package inside {epub_path.name}")

        opf_dir = posixpath.dirname(opf_path)
        opf_root = etree.fromstring(zf.read(opf_path), parser=xml_parser)

        # 2. Metadata
        title_src = epub_path.stem
        author_src = ""
        lang_hint = ""
        for el in opf_root.iter():
            tag = local_tag(el)
            txt = normalize_whitespace("".join(el.itertext()))
            if not txt:
                continue
            if tag == "title" and title_src == epub_path.stem:
                title_src = txt
            elif tag == "creator" and not author_src:
                author_src = txt
            elif tag == "language" and not lang_hint:
                lang_hint = txt.lower()

        # 3. Manifest & Spine
        manifest_items: dict[str, dict[str, str]] = {}
        spine_el: etree._Element | None = None
        for el in opf_root.iter():
            tag = local_tag(el)
            if tag == "item" and el.get("id") and el.get("href"):
                manifest_items[el.get("id", "")] = {
                    "href": el.get("href", ""),
                    "media-type": el.get("media-type", ""),
                    "properties": el.get("properties", ""),
                }
            elif tag == "spine":
                spine_el = el

        is_rtl = (spine_el.get("page-progression-direction", "").lower() == "rtl") if spine_el is not None else False

        spine_hrefs: list[str] = []
        if spine_el is not None:
            for itemref in spine_el:
                if local_tag(itemref) == "itemref":
                    idref = itemref.get("idref", "")
                    item = manifest_items.get(idref)
                    if item:
                        resolved = _resolve_zip_path(opf_dir, item["href"])
                        if resolved in names and resolved not in spine_hrefs:
                            spine_hrefs.append(resolved)

        if not spine_hrefs:
            spine_hrefs = sorted(
                n for n in names if n.lower().endswith((".xhtml", ".html", ".htm"))
            )

        toc_titles = _extract_toc_titles(zf, opf_dir, manifest_items, spine_el)

        # 4. Walk spine documents
        blocks: list[ExtractedBlock] = []
        sample_texts: list[str] = []

        for href in spine_hrefs:
            raw_bytes = zf.read(href)
            doc_root = parse_xhtml_bytes(raw_bytes)
            body = next((el for el in doc_root.iter() if local_tag(el) == "body"), doc_root)

            def _walk_dom(node: etree._Element) -> None:
                for child in node:
                    tag = local_tag(child)
                    if not tag or tag in SKIP_TAGS:
                        continue

                    if tag in BLOCK_TAGS or (tag in CONTAINER_TAGS and not _has_nested_block(child)):
                        # Skip pure image/svg wrappers without prose
                        raw_txt = normalize_whitespace("".join(child.itertext()))
                        if not raw_txt:
                            continue

                        node_path = compute_node_path(doc_root, child)
                        raw_html = etree.tostring(child, encoding="unicode", method="html")
                        segments = _split_element_by_br(child)
                        for sub_idx, (clean_txt, ruby_pairs, tag_map) in enumerate(segments):
                            if not clean_txt:
                                continue
                            is_hd = tag in HEADING_TAGS or (
                                len(segments) == 1 and sub_idx == 0 and is_chapter_heading_text(clean_txt)
                            )
                            # Encode tag_map inside raw_html metadata if needed, or store clean
                            meta_html = raw_html
                            if tag_map:
                                meta_html = f"<!--TAGMAP:{json.dumps(tag_map, ensure_ascii=False)}-->" + raw_html
                            blocks.append(
                                ExtractedBlock(
                                    spine_href=href,
                                    node_path=node_path,
                                    sub_index=sub_idx,
                                    tag_name=tag,
                                    is_heading=is_hd,
                                    raw_html=meta_html,
                                    src_text=clean_txt if len(segments) > 1 else raw_txt,
                                    src_clean_text=clean_txt,
                                    ruby_pairs=ruby_pairs,
                                    tag_map=tag_map,
                                )
                            )
                            if len(sample_texts) < 40:
                                sample_texts.append(clean_txt)
                    else:
                        _walk_dom(child)

            _walk_dom(body)

        sample_blob = "\n".join(sample_texts)
        if lang_override in ("zh", "ja"):
            source_lang = lang_override
        elif lang_hint.startswith("ja"):
            source_lang = "ja"
        elif lang_hint.startswith("zh"):
            source_lang = "zh"
        else:
            source_lang = detect_cjk_language(sample_blob)

        return ParsedEpub(
            title_src=title_src,
            author_src=author_src,
            source_lang=source_lang,
            opf_path=opf_path,
            is_rtl=is_rtl,
            spine_hrefs=spine_hrefs,
            toc_titles=toc_titles,
            blocks=blocks,
        )


def ingest_epub_to_db(
    db: Database,
    epub_path: Path,
    genre_preset: str | None = None,
    honorifics_mode: str = "keep",
    lang_override: str | None = None,
    filter_watermarks: bool = True,
    seed_cultivation_glossary: bool = True,
) -> int:
    """Parse an EPUB file, segment chapters (including monolithic HTML splitting), and persist to SQLite."""
    from app.translator.presets import CULTIVATION_STARTER_GLOSSARY

    parsed = parse_epub_file(epub_path, lang_override=lang_override)

    if not genre_preset:
        genre_preset = "zh_cultivation" if parsed.source_lang == "zh" else "ja_ln"

    # Group blocks into logical chapters (splitting giant monolithic spine files on headings)
    chapters_data: list[dict[str, Any]] = []
    current_ch: dict[str, Any] | None = None

    # Count blocks per spine_href to detect monolithic single-file EPUBs
    href_counts: dict[str, int] = {}
    for blk in parsed.blocks:
        href_counts[blk.spine_href] = href_counts.get(blk.spine_href, 0) + 1

    for blk in parsed.blocks:
        is_monolithic_href = href_counts.get(blk.spine_href, 0) > 120
        need_new_ch = (
            current_ch is None
            or current_ch["spine_href"] != blk.spine_href
            or (
                is_monolithic_href
                and blk.is_heading
                and len(current_ch["blocks"]) >= 3
            )
        )
        if need_new_ch:
            toc_title = parsed.toc_titles.get(blk.spine_href)
            ch_title = blk.src_clean_text if blk.is_heading else (toc_title or f"Section {len(chapters_data) + 1}")
            current_ch = {
                "chapter_index": len(chapters_data) + 1,
                "spine_href": blk.spine_href,
                "title_src": ch_title[:200],
                "blocks": [],
            }
            chapters_data.append(current_ch)
        current_ch["blocks"].append(blk)

    # Fallback if EPUB had zero text blocks
    if not chapters_data:
        chapters_data.append(
            {
                "chapter_index": 1,
                "spine_href": parsed.spine_hrefs[0] if parsed.spine_hrefs else "",
                "title_src": parsed.title_src,
                "blocks": [],
            }
        )

    settings_json = json.dumps(
        {
            "filter_watermarks": filter_watermarks,
            "seed_cultivation_glossary": seed_cultivation_glossary,
            "polish_enabled": False,
        }
    )

    with db.write_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO books (
                title_src, author_src, source_lang, genre_preset,
                honorifics_mode, epub_path, opf_path, is_rtl, status, settings_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)
            """,
            (
                parsed.title_src,
                parsed.author_src,
                parsed.source_lang,
                genre_preset,
                honorifics_mode,
                str(epub_path),
                parsed.opf_path,
                1 if parsed.is_rtl else 0,
                settings_json,
            ),
        )
        book_id = int(cur.lastrowid)

        ruby_counts: dict[tuple[str, str], int] = {}

        # Phase A runs synchronously here so the review queue exists before the
        # first batch is translated. Cross-chapter repetition needs the whole
        # book, so it is computed once up front.
        repetition_map = detect_repetition(
            [[blk.src_clean_text for blk in ch["blocks"]] for ch in chapters_data]
        )

        for ch in chapters_data:
            ch_cur = conn.execute(
                """
                INSERT INTO chapters (book_id, chapter_index, spine_href, title_src, status)
                VALUES (?, ?, ?, ?, 'pending')
                """,
                (book_id, ch["chapter_index"], ch["spine_href"], ch["title_src"]),
            )
            ch_id = int(ch_cur.lastrowid)

            block_total = len(ch["blocks"])
            for p_idx, blk in enumerate(ch["blocks"], start=1):
                for surf, read in blk.ruby_pairs:
                    ruby_counts[(surf, read)] = ruby_counts.get((surf, read), 0) + 1

                src_text = normalize_source(blk.src_text)
                src_clean = normalize_source(blk.src_clean_text)
                src_hash = text_hash(src_clean)

                skip_reason = None
                if filter_watermarks and is_watermark_line(src_clean):
                    # Only blocks that are essentially all ad are dropped. A
                    # narrative paragraph carrying an inline URL is real text:
                    # it is classified below and waits in the review queue.
                    if is_mostly_watermark(src_clean):
                        skip_reason = "watermark"
                elif is_ornamental_divider(src_clean):
                    skip_reason = "divider"

                decision = classify_block(
                    src_clean,
                    position=position_bucket(p_idx, block_total),
                    repetition=repetition_map.get(src_clean),
                    is_heading_candidate=blk.is_heading,
                )
                block_class = decision.block_class
                suppress_state: str | None = None
                suppress_confidence: str | None = decision.confidence
                suppress_reason = decision.reason
                suppress_rule = decision.rule

                if skip_reason:
                    # The legacy watermark/divider filters keep their meaning:
                    # the block is not part of the book at all.
                    status = "skipped"
                    block_class = block_class if block_class != "body" else (
                        "scene_break" if skip_reason == "divider" else "watermark"
                    )
                    trans_val = src_clean if skip_reason == "divider" else ""
                elif decision.suppressed:
                    status = "suppressed"
                    suppress_state = "auto"
                    trans_val = ""
                else:
                    status = "pending"
                    trans_val = None

                conn.execute(
                    """
                    INSERT INTO paragraphs (
                        book_id, chapter_id, para_index, spine_href, node_xpath,
                        sub_index, raw_html, src_text, src_clean_text, trans_text, status,
                        block_class, suppress_state, suppress_confidence, suppress_reason,
                        suppress_rule, source_hash
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        book_id,
                        ch_id,
                        p_idx,
                        blk.spine_href,
                        blk.node_path,
                        blk.sub_index,
                        blk.raw_html,
                        src_text,
                        src_clean,
                        trans_val,
                        status,
                        block_class,
                        suppress_state,
                        suppress_confidence,
                        suppress_reason,
                        suppress_rule,
                        src_hash,
                    ),
                )

        for (surf, read), occ in ruby_counts.items():
            conn.execute(
                """
                INSERT INTO ruby_hints (book_id, surface, reading, occurrences)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(book_id, surface, reading) DO UPDATE SET occurrences = occurrences + excluded.occurrences
                """,
                (book_id, surf, read, occ),
            )

        if genre_preset == "zh_cultivation" and seed_cultivation_glossary:
            for item in CULTIVATION_STARTER_GLOSSARY:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO glossary (book_id, src_term, en_term, category, notes, locked, source)
                    VALUES (?, ?, ?, ?, ?, 1, 'seed')
                    """,
                    (book_id, item["src"], item["en"], item["category"], item.get("notes", "")),
                )

    db.refresh_book_counts(book_id)
    db.log_job(book_id, "info", f"Imported '{parsed.title_src}' ({parsed.source_lang}, {len(chapters_data)} chapters).")
    log_cleanup_summary(db, book_id)
    return book_id
