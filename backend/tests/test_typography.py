from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from app.db import Database
from app.epub.exporter import export_book_epub
from app.epub.parser import ingest_epub_to_db
from app.epub.typography import (
    apply_typography,
    format_chapter_title,
    parse_chapter_heading,
    title_case,
)


def _build_epub(dest: Path) -> Path:
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OPS/package.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OPS/package.opf",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>排版测试</dc:title><dc:creator>作者</dc:creator><dc:language>zh</dc:language>"
            "</metadata>"
            '<manifest><item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ch2" href="text/ch2.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine toc="ncx"><itemref idref="ch1"/><itemref idref="ch2"/></spine></package>',
        )
        zf.writestr(
            "OPS/text/ch1.xhtml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>c1</title></head><body>'
            "<h1>第1章 初入宗门</h1>"
            "<p>他站在山门前。</p>"
            "<p>***</p>"
            "<p>他抬头望向云海。</p>"
            "</body></html>",
        )
        zf.writestr(
            "OPS/text/ch2.xhtml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>c2</title></head><body>'
            "<h1>第2章 拜师</h1>"
            "<p>李木跪了下来。</p>"
            "</body></html>",
        )
    return dest


def test_typography_golden_pairs() -> None:
    cases = {
        '"Where are we going?" she asked. "i do not know," he replied.':
            "“Where are we going?” she asked. “I do not know,” he replied.",
        "he said. the door was open... but nobody came.":
            "He said. The door was open… But nobody came.",
        "dont  do   that , please .": "Dont do that, please.",
        "It cost 5 -- maybe more--than i thought":
            "It cost 5 — maybe more—than I thought",
        "he said, \"Don't move,\" and left.":
            "He said, “Don’t move,” and left.",
        "Mr. Smith arrived at 5 p.m. and left.":
            "Mr. Smith arrived at 5 p.m. and left.",
        "'What?' he asked. 'Nothing.'": "‘What?’ he asked. ‘Nothing.’",
        "他说：“走吧。”然后转身离开。": "他说：“走吧。”然后转身离开。",
        "The 5'6\" man smiled.": "The 5'6\" man smiled.",
        'He said "hi". Then he left.': "He said “hi.” Then he left.",
        '"Wait", she said.': "“Wait,” she said.",
    }
    for source, expected in cases.items():
        assert apply_typography(source) == expected


def test_typography_is_idempotent() -> None:
    samples = [
        '"Where are we going?" she asked.',
        "“Wait… what?” he said.",
        "Version 2.0 is out -- finally.",
        "„odd quote“ and [[i:1]]inline[[/i:1]] markers.",
        "li mu bowed to 长老.",
        "\n\n  spaced   out  \n",
    ]
    for sample in samples:
        once = apply_typography(sample, protect=("Li Mu",))
        assert apply_typography(once, protect=("Li Mu",)) == once


def test_glossary_terms_keep_their_authoritative_casing() -> None:
    assert apply_typography("li mu lowered his head", protect=("Li Mu",)) == (
        "Li Mu lowered his head"
    )
    # Inline markup survives the pass untouched.
    assert apply_typography("[[i:1]]Qi Condensation[[/i:1]] aura", protect=()) == (
        "[[i:1]]Qi Condensation[[/i:1]] aura"
    )
    # URLs and addresses are code-like: dashes and quotes stay as written.
    assert apply_typography("see http://a--b.com/x?y='z' for more") == (
        "See http://a--b.com/x?y='z' for more"
    )


@pytest.mark.parametrize(
    ("text", "number", "title"),
    [
        ("第12章 破阵", 12, "破阵"),
        ("第十二章 破阵", 12, "破阵"),
        ("第一百零五章 血战", 105, "血战"),
        ("第2話 出会い", 2, "出会い"),
        ("Chapter 3: The Long Road", 3, "The Long Road"),
        ("序章", None, "Prologue"),
        ("番外 婚礼", None, "Side Story: 婚礼"),
        ("Phones and tables", None, None),
    ],
)
def test_parse_chapter_heading(text: str, number: int | None, title: str | None) -> None:
    heading = parse_chapter_heading(text)
    if title is None:
        assert heading is None
        return
    assert heading is not None
    assert heading.number == number
    assert heading.title == title


def test_format_chapter_title() -> None:
    assert format_chapter_title(12, "Breaking the Formation") == (
        "Chapter 12: Breaking the Formation"
    )
    assert format_chapter_title(5, "chapter 5: the long road") == "Chapter 5: the Long Road"
    assert format_chapter_title(7, None) == "Chapter 7"
    assert format_chapter_title(3, "Prologue") == "Prologue"
    assert format_chapter_title(3, "The Lord of the Flies") == (
        "Chapter 3: The Lord of the Flies"
    )
    # A number inside the heading is authoritative.
    assert format_chapter_title(4, "第一章 试炼", "{n}. {title}") == "1. 试炼"


def test_title_case_keeps_acronyms_and_small_words() -> None:
    assert title_case("the lord of the flies") == "The Lord of the Flies"
    assert title_case("NASA and the RPG") == "NASA and the RPG"
    assert title_case("a song of ice and fire") == "A Song of Ice and Fire"


def test_clean_export_applies_typography_and_formats_headings(tmp_path: Path) -> None:
    db = Database(tmp_path / "typeset.db")
    db.init_schema()
    book_id = ingest_epub_to_db(db, _build_epub(tmp_path / "book.epub"))

    with db.write_conn() as conn:
        conn.execute("UPDATE chapters SET title_en = 'First Steps' WHERE book_id = ? AND chapter_index = 1", (book_id,))
        conn.execute("UPDATE chapters SET title_en = 'Taking a Master' WHERE book_id = ? AND chapter_index = 2", (book_id,))
        conn.execute(
            "UPDATE paragraphs SET status = 'done', trans_text = ? WHERE book_id = ? AND para_index = 2",
            ("he said \"please wait\" and left...", book_id),
        )
        conn.execute(
            "UPDATE paragraphs SET status = 'done', trans_text = ? WHERE book_id = ? AND para_index = 4",
            ("the clouds were endless", book_id),
        )
        conn.execute(
            "UPDATE paragraphs SET status = 'done', trans_text = ? WHERE book_id = ? AND para_index = 2 AND chapter_id = 2",
            ("li mu knelt down", book_id),
        )
        conn.execute(
            "INSERT INTO glossary (book_id, src_term, en_term, category, source) VALUES (?, ?, ?, 'character', 'user')",
            (book_id, "李木", "Li Mu"),
        )
        conn.execute(
            "UPDATE paragraphs SET status = 'done', trans_text = ? WHERE book_id = ? AND para_index = 1",
            ("Chapter 1: First Steps", book_id),
        )

    out = export_book_epub(db, book_id, mode="clean", output_dir=tmp_path / "out")
    with zipfile.ZipFile(out) as zf:
        text = "\n".join(
            zf.read(name).decode("utf-8")
            for name in zf.namelist()
            if name.endswith(".xhtml")
        )

    assert "<h2>Chapter 1: First Steps</h2>" in text
    assert "<h2>Chapter 2: Taking a Master</h2>" in text
    # The heading paragraph is rendered once, not repeated in the body.
    assert "<p>Chapter 1: First Steps</p>" not in text
    # Dialogue typography and sentence casing.
    assert "He said “please wait” and left…" in text
    assert "The clouds were endless" in text
    # Glossary casing is authoritative even in the exported text.
    assert "Li Mu knelt down" in text
    # Scene breaks become one ornament, dividers never leak.
    assert '<p class="scene-break">⁂</p>' in text
    assert "***" not in text


def test_clean_export_uses_book_heading_pattern(tmp_path: Path) -> None:
    db = Database(tmp_path / "pattern.db")
    db.init_schema()
    book_id = ingest_epub_to_db(db, _build_epub(tmp_path / "book.epub"))

    with db.write_conn() as conn:
        conn.execute("UPDATE chapters SET title_en = 'First Steps' WHERE book_id = ? AND chapter_index = 1", (book_id,))
        conn.execute("UPDATE chapters SET title_en = 'Taking a Master' WHERE book_id = ? AND chapter_index = 2", (book_id,))
        conn.execute(
            "UPDATE books SET settings_json = ? WHERE id = ?",
            ('{"heading_format": "{n}. {title}"}', book_id),
        )
        conn.execute(
            "UPDATE paragraphs SET status = 'done', trans_text = 'body line' WHERE book_id = ? AND block_class = 'body'",
            (book_id,),
        )

    out = export_book_epub(db, book_id, mode="clean", output_dir=tmp_path / "out")
    with zipfile.ZipFile(out) as zf:
        text = "\n".join(
            zf.read(name).decode("utf-8")
            for name in zf.namelist()
            if name.endswith(".xhtml")
        )
    assert "<h2>1. First Steps</h2>" in text
    assert "Chapter 1:" not in text
