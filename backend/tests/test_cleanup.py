from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.deps import app_state
from app.epub.classify import (
    classify_block,
    detect_repetition,
    normalize_source,
    position_bucket,
    text_hash,
)
from app.epub.cleanup import (
    decisions as cleanup_decisions,
    reclassify,
    review_items,
    set_decision,
    summary,
)
from app.epub.exporter import export_book_epub
from app.epub.normalizer import is_mostly_watermark, is_watermark_line, strip_watermark_spans
from app.epub.parser import ingest_epub_to_db
from app.main import app


def _build_epub(
    dest: Path, chapters: int = 3, extra_first_chapter: tuple[str, ...] = ()
) -> Path:
    """Three chapters, each with a body line and a repeated site footer."""
    items = "".join(
        f'<item id="ch{i}" href="text/ch{i}.xhtml" media-type="application/xhtml+xml"/>'
        for i in range(1, chapters + 1)
    )
    spine = "".join(f'<itemref idref="ch{i}"/>' for i in range(1, chapters + 1))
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
            "<dc:title>清理测试</dc:title><dc:creator>作者</dc:creator><dc:language>zh</dc:language>"
            f"</metadata><manifest>{items}</manifest>"
            f'<spine toc="ncx">{spine}</spine></package>',
        )
        for i in range(1, chapters + 1):
            extra = "".join(f"<p>{block}</p>" for block in extra_first_chapter) if i == 1 else ""
            zf.writestr(
                f"OPS/text/ch{i}.xhtml",
                '<?xml version="1.0" encoding="utf-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>c</title></head><body>'
                f"<h1>第{i}章 修炼之路</h1>"
                f"<p>他站在山门前，体内灵力翻涌，这是第{i}章的正文。</p>"
                f"{extra}"
                "<p>某某小说网欢迎您</p>"
                "</body></html>",
            )
    return dest


def test_normalize_source_is_conservative() -> None:
    assert normalize_source("ＡＢＣ１２３") == "ABC123"
    assert normalize_source("林\u200b枫\u200d站在这里") == "林枫站在这里"
    assert normalize_source("a\u00a0\t b\r\n\r\n\r\nc") == "a b\n\nc"
    assert normalize_source("他站在山门前，体内灵力翻涌。") == "他站在山门前，体内灵力翻涌。"


def test_link_only_blocks_are_suppressed_but_dialogue_is_not() -> None:
    promo = classify_block("加入书友群：123456789", position="end")
    assert promo.block_class == "promo"
    assert promo.confidence == "high"
    assert promo.suppressed

    dialogue = classify_block(
        "“我在网上看到的，说是在www.example.com上面有完整版，”他压低声音说道，“你千万别告诉别人。”",
        position="middle",
    )
    assert dialogue.block_class == "promo"
    assert dialogue.confidence == "medium"
    assert not dialogue.suppressed


def test_repeated_footer_is_a_high_confidence_watermark() -> None:
    repeat = detect_repetition(
        [
            ["正文一", "某某小说网欢迎您"],
            ["正文二", "某某小说网欢迎您"],
            ["正文三", "某某小说网欢迎您"],
        ]
    )
    key = normalize_source("某某小说网欢迎您")
    assert repeat[key].count == 3
    assert repeat[key].same_position

    decision = classify_block(
        "某某小说网欢迎您",
        position="end",
        repetition=repeat[key],
    )
    assert decision.block_class == "watermark"
    assert decision.confidence == "high"
    assert decision.suppressed


def test_structural_classes_are_never_suppressed() -> None:
    assert classify_block("第12章 破阵").block_class == "heading"
    assert classify_block("***").block_class == "scene_break"
    assert not classify_block("***").suppressed

    note = classify_block("求月票，求推荐票，谢谢大家！")
    assert note.block_class == "author_note"
    assert note.confidence == "medium"
    assert not note.suppressed

    nav = classify_block("下一章")
    assert nav.block_class == "navigation"
    assert not nav.suppressed

    body = classify_block("他缓缓睁开眼睛，看着天边的朝阳，心中一片平静。")
    assert body.block_class == "body"
    assert not body.suppressed


def test_ingest_suppresses_repeated_footers_and_keeps_body(tmp_path: Path) -> None:
    db = Database(tmp_path / "clean.db")
    db.init_schema()
    book_id = ingest_epub_to_db(db, _build_epub(tmp_path / "book.epub"))

    with db.read_conn() as conn:
        rows = conn.execute(
            """
            SELECT p.src_text, p.status, p.block_class, p.suppress_state, p.suppress_rule,
                   p.source_hash
            FROM paragraphs p WHERE p.book_id = ?
            """,
            (book_id,),
        ).fetchall()

    by_text = {r["src_text"]: r for r in rows}
    footer = by_text["某某小说网欢迎您"]
    assert footer["status"] == "suppressed"
    assert footer["block_class"] == "watermark"
    assert footer["suppress_state"] == "auto"
    assert footer["suppress_rule"] == "repeat_same_position"
    assert footer["source_hash"]

    bodies = [r for r in rows if r["src_text"].startswith("他站在山门前")]
    assert len(bodies) == 3
    assert all(r["status"] == "pending" for r in bodies)
    assert all(r["block_class"] == "body" for r in bodies)

    headings = [r for r in rows if r["src_text"].startswith("第")]
    assert headings and all(r["block_class"] == "heading" for r in headings)

    # Suppressed blocks count toward progress, so the book is not stuck at 0%.
    with db.read_conn() as conn:
        counts = conn.execute(
            "SELECT total_paras, done_paras FROM books WHERE id = ?", (book_id,)
        ).fetchone()
    assert counts["done_paras"] == 3  # the three suppressed footers


def test_inline_ad_does_not_destroy_narrative_text() -> None:
    narrative = (
        "与王宝乐www.00kxs.com达成共识，纸人闭上了眼睛，其身体外明显有波动扭曲，"
        "似在用一种王宝乐不了解的手段去感应整个幻星。"
    )
    assert is_watermark_line(narrative)
    assert not is_mostly_watermark(narrative)

    pure = "请记住本书首发域名：www.00kxs.com"
    assert is_mostly_watermark(pure)
    assert strip_watermark_spans(pure) == ""


def test_ingest_keeps_paragraphs_that_merely_mention_a_site(tmp_path: Path) -> None:
    db = Database(tmp_path / "inline.db")
    db.init_schema()
    narrative = (
        "与王宝乐www.00kxs.com达成共识，纸人闭上了眼睛，其身体外明显有波动扭曲，"
        "似在用一种王宝乐不了解的手段去感应整个幻星。"
    )
    pure_ad = "请记住本书首发域名：www.00kxs.com"
    book_id = ingest_epub_to_db(
        db,
        _build_epub(
            tmp_path / "book.epub",
            chapters=1,
            extra_first_chapter=(narrative, pure_ad),
        ),
    )

    with db.read_conn() as conn:
        rows = {
            r["src_text"]: r
            for r in conn.execute(
                "SELECT src_text, status, block_class FROM paragraphs WHERE book_id = ?",
                (book_id,),
            ).fetchall()
        }

    # The narrative block keeps its text and stays translatable; it is only
    # flagged for review (a long sentence mentioning a URL is not junk).
    assert rows[narrative]["status"] == "pending"
    assert rows[narrative]["block_class"] == "promo"
    # A block that is nothing but the ad is skipped, as before.
    assert rows[pure_ad]["status"] == "skipped"


def test_decisions_apply_to_every_occurrence_and_survive_reclassify(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "decide.db")
    db.init_schema()
    book_id = ingest_epub_to_db(db, _build_epub(tmp_path / "book.epub"))

    # Restore every footer occurrence.
    footer_hash = text_hash("某某小说网欢迎您")
    result = set_decision(db, book_id, footer_hash, "keep", "watermark", "某某小说网欢迎您")
    assert result["affected"] == 3

    with db.read_conn() as conn:
        statuses = {
            r["src_text"]: r["status"]
            for r in conn.execute(
                "SELECT src_text, status FROM paragraphs WHERE book_id = ?", (book_id,)
            ).fetchall()
        }
    assert statuses["某某小说网欢迎您"] == "pending"

    # The user decision must survive a reclassify run.
    reclassify(db, book_id)
    with db.read_conn() as conn:
        status = conn.execute(
            "SELECT status FROM paragraphs WHERE book_id = ? AND src_text = '某某小说网欢迎您'",
            (book_id,),
        ).fetchone()["status"]
    assert status == "pending"

    # Suppress one body paragraph by hash: it leaves every chapter's export.
    body_hash = text_hash("他站在山门前，体内灵力翻涌，这是第2章的正文。")
    result = set_decision(db, book_id, body_hash, "suppress", "body", "body")
    assert result["affected"] == 1
    out = export_book_epub(db, book_id, mode="clean", output_dir=tmp_path / "exports")
    with zipfile.ZipFile(out) as zf:
        text = "\n".join(
            zf.read(name).decode("utf-8")
            for name in zf.namelist()
            if name.endswith(".xhtml")
        )
    assert "这是第2章的正文" not in text
    assert "这是第1章的正文" in text

    assert [d["decision"] for d in cleanup_decisions(db, book_id)] == ["suppress", "keep"]


def test_reclassify_restores_legacy_skipped_narrative_but_not_dividers(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "legacy.db")
    db.init_schema()
    narrative = "与王宝乐www.00kxs.com达成共识，纸人闭上了眼睛，其身体外明显有波动扭曲。"
    book_id = ingest_epub_to_db(
        db,
        _build_epub(
            tmp_path / "book.epub",
            chapters=1,
            extra_first_chapter=(narrative, "——"),
        ),
    )

    # Simulate the old ingest, which dropped any block matching a URL pattern.
    with db.write_conn() as conn:
        conn.execute(
            "UPDATE paragraphs SET status = 'skipped' WHERE book_id = ? AND src_text = ?",
            (book_id, narrative),
        )

    result = reclassify(db, book_id)
    assert result["restored"] == 1

    with db.read_conn() as conn:
        statuses = {
            r["src_text"]: r["status"]
            for r in conn.execute(
                "SELECT src_text, status FROM paragraphs WHERE book_id = ?", (book_id,)
            ).fetchall()
        }
    assert statuses[narrative] == "pending"
    assert statuses["——"] == "skipped"


def test_summary_and_review_queue(tmp_path: Path) -> None:
    db = Database(tmp_path / "review.db")
    db.init_schema()
    book_id = ingest_epub_to_db(db, _build_epub(tmp_path / "book.epub"))

    stats = summary(db, book_id)
    assert stats["suppressed"] == 3
    assert stats["classes"]["watermark"] == 3
    assert stats["review_count"] == 3
    # 3 suppressed out of 9 blocks is far above the 3% safety threshold.
    assert stats["suppress_ratio"] > 0.03
    assert stats["needs_attention"] is True

    items = review_items(db, book_id)
    assert len(items) == 1
    assert items[0]["text_hash"] == text_hash("某某小说网欢迎您")
    assert len(items[0]["occurrences"]) == 3
    assert items[0]["context"]["before"]


def test_cleanup_api_roundtrip(tmp_path: Path, monkeypatch: Any) -> None:
    test_db = Database(tmp_path / "api.db")
    test_db.init_schema()
    monkeypatch.setattr(app_state, "db", test_db)
    monkeypatch.setattr(app_state.worker, "db", test_db)
    book_id = ingest_epub_to_db(test_db, _build_epub(tmp_path / "book.epub"))

    with TestClient(app) as client:
        res = client.get(f"/api/cleanup/{book_id}")
        assert res.status_code == 200
        payload = res.json()
        assert payload["summary"]["suppressed"] == 3
        assert len(payload["items"]) == 1

        footer_hash = text_hash("某某小说网欢迎您")
        decided = client.post(
            f"/api/cleanup/{book_id}/decisions",
            json={"text_hash": footer_hash, "decision": "keep", "block_class": "watermark"},
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["affected"] == 3
        assert decided.json()["summary"]["suppressed"] == 0

        bad = client.post(
            f"/api/cleanup/{book_id}/decisions",
            json={"text_hash": "nope", "decision": "keep"},
        )
        assert bad.status_code == 400

        reclass = client.post(f"/api/cleanup/{book_id}/reclassify")
        assert reclass.status_code == 200
        assert reclass.json()["summary"]["suppressed"] == 0
