from __future__ import annotations

import zipfile
from pathlib import Path
from lxml import etree

from app.db import Database
from app.epub.exporter import export_book_epub
from app.epub.parser import ingest_epub_to_db


def _build_chinese_br_epub(dest: Path) -> None:
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OPS/package.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            "</container>",
        )
        zf.writestr(
            "OPS/package.opf",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:title>修真测试</dc:title><dc:creator>作者</dc:creator><dc:language>zh</dc:language>'
            "</metadata>"
            '<manifest>'
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '<item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine toc="ncx"><itemref idref="ch1"/></spine>'
            "</package>",
        )
        zf.writestr(
            "OPS/toc.ncx",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
            "<navMap>"
            '<navPoint id="np1" playOrder="1"><navLabel><text>第一章 初入宗门</text></navLabel><content src="text/ch1.xhtml"/></navPoint>'
            "</navMap></ncx>",
        )
        zf.writestr(
            "OPS/text/ch1.xhtml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Ch1</title></head><body>'
            "<h1>第一章 初入宗门</h1>"
            '<div class="content">'
            "林枫站在青云宗山门前，体内<em>炼气期</em>的灵气微微波动。<br/><br/>"
            "请记住本书首发域名www.example.com<br/><br/>"
            "***<br/><br/>"
            "“师兄，请留步。”他抱拳说道。"
            "</div>"
            "</body></html>",
        )


def _build_japanese_rtl_epub(dest: Path) -> None:
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            "</container>",
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:title>剣聖の物語</dc:title><dc:language>ja</dc:language>'
            "</metadata>"
            '<manifest>'
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="p1" href="p1.xhtml" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine page-progression-direction="rtl"><itemref idref="p1"/></spine>'
            "</package>",
        )
        zf.writestr(
            "OEBPS/nav.xhtml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            '<head><title>TOC</title></head>'
            '<body><nav epub:type="toc"><ol><li><a href="p1.xhtml">第一話</a></li></ol></nav></body></html>',
        )
        zf.writestr(
            "OEBPS/p1.xhtml",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>第一話</title></head><body>'
            '<p><ruby>剣聖<rp>(</rp><rt>けんせい</rt><rp>)</rp></ruby>は<a href="#fn1">微笑んだ</a>。</p>'
            "</body></html>",
        )


def test_chinese_br_epub_ingest_and_dual_export(tmp_path: Path, make_chinese_br_epub) -> None:
    db = Database(tmp_path / "test.db")
    db.init_schema()
    src_epub = make_chinese_br_epub(tmp_path / "cn.epub")

    book_id = ingest_epub_to_db(db, src_epub)

    with db.read_conn() as conn:
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        assert book["source_lang"] == "zh"
        assert book["genre_preset"] == "zh_cultivation"
        paras = conn.execute(
            "SELECT * FROM paragraphs WHERE book_id = ? ORDER BY para_index ASC", (book_id,)
        ).fetchall()
        # Expect: heading + 4 <br>-split lines (1 watermark skipped, 1 divider skipped)
        assert len(paras) == 5
        assert paras[2]["status"] == "skipped"  # watermark
        assert paras[3]["status"] == "skipped"  # *** divider
        assert "[[i:1]]炼气期[[/i:1]]" in paras[1]["src_clean_text"]

        # Seeded cultivation glossary present
        g_cnt = conn.execute("SELECT COUNT(*) FROM glossary WHERE book_id = ?", (book_id,)).fetchone()[0]
        assert g_cnt > 10

    # Simulate translations
    with db.write_conn() as conn:
        conn.execute(
            "UPDATE chapters SET title_en = 'Chapter 1: Entering the Sect' WHERE book_id = ?", (book_id,)
        )
        conn.execute(
            "UPDATE paragraphs SET trans_text = 'Chapter 1: Entering the Sect', status = 'done' WHERE book_id = ? AND para_index = 1",
            (book_id,),
        )
        conn.execute(
            "UPDATE paragraphs SET trans_text = 'Lin Feng stood before the Azure Cloud Sect gate, his [[i:1]]Qi Condensation[[/i:1]] aura stirring.', status = 'done' WHERE book_id = ? AND para_index = 2",
            (book_id,),
        )
        conn.execute(
            "UPDATE paragraphs SET trans_text = '\"Senior Brother, please wait,\" he said with cupped fists.', status = 'done' WHERE book_id = ? AND para_index = 5",
            (book_id,),
        )

    out_a = export_book_epub(db, book_id, mode="preserve", output_dir=tmp_path)
    out_b = export_book_epub(db, book_id, mode="clean", output_dir=tmp_path)

    for out_path in (out_a, out_b):
        assert out_path.exists()
        with zipfile.ZipFile(out_path, "r") as zf:
            infos = zf.infolist()
            assert infos[0].filename == "mimetype"
            assert infos[0].compress_type == zipfile.ZIP_STORED
            all_text = ""
            for info in infos:
                if info.filename.endswith((".xhtml", ".opf", ".ncx")):
                    all_text += zf.read(info.filename).decode("utf-8", errors="replace")
            assert "Lin Feng stood before the Azure Cloud Sect gate" in all_text
            assert "<em>Qi Condensation</em>" in all_text
            assert "请记住本书首发域名" not in all_text
            assert "[[i:1]]" not in all_text
            assert "<dc:language>en</dc:language>" in all_text


def test_japanese_rtl_ruby_epub(tmp_path: Path) -> None:
    db = Database(tmp_path / "jp.db")
    db.init_schema()
    src_epub = tmp_path / "jp.epub"
    _build_japanese_rtl_epub(src_epub)

    book_id = ingest_epub_to_db(db, src_epub)

    with db.read_conn() as conn:
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        assert book["source_lang"] == "ja"
        assert book["genre_preset"] == "ja_ln"
        assert book["is_rtl"] == 1

        hints = conn.execute("SELECT surface, reading FROM ruby_hints WHERE book_id = ?", (book_id,)).fetchall()
        assert len(hints) == 1
        assert hints[0]["surface"] == "剣聖"
        assert hints[0]["reading"] == "けんせい"

        p = conn.execute("SELECT * FROM paragraphs WHERE book_id = ?", (book_id,)).fetchone()
        assert "けんせい" not in p["src_clean_text"]
        assert "剣聖は[[fn:1]]微笑んだ[[/fn:1]]。" == p["src_clean_text"]

    with db.write_conn() as conn:
        conn.execute("UPDATE chapters SET title_en = 'Episode 1' WHERE book_id = ?", (book_id,))
        conn.execute(
            "UPDATE paragraphs SET trans_text = 'The Sword Saint [[fn:1]]smiled[[/fn:1]].', status = 'done' WHERE id = ?",
            (p["id"],),
        )

    out_a = export_book_epub(db, book_id, mode="preserve", output_dir=tmp_path)
    with zipfile.ZipFile(out_a, "r") as zf:
        opf = zf.read("OEBPS/content.opf").decode("utf-8")
        assert 'page-progression-direction="ltr"' in opf
        nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        assert "Episode 1" in nav
        p1 = zf.read("OEBPS/p1.xhtml").decode("utf-8")
        assert "writing-mode: horizontal-tb !important" in p1
        assert '<a href="#fn1">smiled</a>' in p1
        # Confirm valid XML parsing
        etree.fromstring(p1.encode("utf-8"))
