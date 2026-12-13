from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.db import Database
from app.deps import app_state
from app.epub.parser import ingest_epub_to_db
from app.epub.snapshots import SnapshotBlocked, build_snapshot, chapter_readiness
from app.glossary_revisions import (
    apply_revision,
    normalize_style,
    plan_revision,
    record_glossary_change,
    style_instructions,
)
from app.llm.server_mgr import LlamaServerManager
from app.main import app
from app.translator.pipeline import EventBus, TranslationWorker


def _build_epub(dest: Path, chapters: int = 2) -> Path:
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
            "<dc:title>词表测试</dc:title><dc:creator>作者</dc:creator><dc:language>zh</dc:language>"
            f"</metadata><manifest>{items}</manifest>"
            f'<spine toc="ncx">{spine}</spine></package>',
        )
        for i in range(1, chapters + 1):
            zf.writestr(
                f"OPS/text/ch{i}.xhtml",
                '<?xml version="1.0" encoding="utf-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>c</title></head><body>'
                f"<h1>第{i}章 初入宗门</h1>"
                "<p>林枫站在青云宗山门前。</p>"
                "<p>他抬头望向云海。</p>"
                "</body></html>",
            )
    return dest


def _seed_book(tmp_path: Path) -> tuple[Database, int]:
    db = Database(tmp_path / "revisions.db")
    db.init_schema()
    book_id = ingest_epub_to_db(db, _build_epub(tmp_path / "book.epub"))
    with db.write_conn() as conn:
        conn.execute(
            """
            UPDATE paragraphs
            SET status = 'done',
                trans_text = CASE
                    WHEN src_text LIKE '%林枫%' THEN 'LinFeng stood before the Azure Cloud Sect gate.'
                    ELSE 'He raised his head toward the sea of clouds.'
                END
            WHERE book_id = ?
            """,
            (book_id,),
        )
    return db, book_id


def _api_client() -> TestClient:
    return TestClient(app)


def test_glossary_edit_bumps_book_revision_and_audits(tmp_path: Path, monkeypatch: Any) -> None:
    db = Database(tmp_path / "api.db")
    db.init_schema()
    book_id = ingest_epub_to_db(db, _build_epub(tmp_path / "api.epub"))
    monkeypatch.setattr(app_state, "db", db)
    monkeypatch.setattr(app_state.worker, "db", db)

    with _api_client() as client:
        created = client.post(
            f"/api/glossary/{book_id}",
            json={"src_term": "林枫", "en_term": "Lin Feng", "category": "character"},
        ).json()
        assert created["rev"] > 0

        listing = client.get(f"/api/glossary/{book_id}").json()
        assert listing["glossary_rev"] == 1
        assert listing["style"]["spelling"] == "US"

        client.patch(
            f"/api/glossary/item/{created['id']}",
            json={"en_term": "Lin Feng", "speech_style": "formal"},
        )
        client.patch(
            f"/api/glossary/item/{created['id']}",
            json={"relationships": "Lin Yue's older brother"},
        )

        history = client.get(f"/api/glossary/{book_id}/revisions").json()
        assert history["glossary_rev"] == 3
        fields = {e["field"] for e in history["entries"]}
        assert "speech_style" in fields
        assert "relationships" in fields


def test_cosmetic_rename_is_applied_deterministically(tmp_path: Path) -> None:
    db, book_id = _seed_book(tmp_path)
    with db.write_conn() as conn:
        conn.execute(
            "INSERT INTO glossary (book_id, src_term, en_term, category, source) VALUES (?, '林枫', 'LinFeng', 'character', 'user')",
            (book_id,),
        )
        term_id = conn.execute(
            "SELECT id FROM glossary WHERE book_id = ? AND src_term = '林枫'", (book_id,)
        ).fetchone()["id"]

    with db.write_conn() as conn:
        record_glossary_change(
            conn, book_id, term_id, "林枫", "update", [("en_term", "LinFeng", "Lin Feng")]
        )
    with db.write_conn() as conn:
        conn.execute("UPDATE glossary SET en_term = 'Lin Feng' WHERE id = ?", (term_id,))

    plan = plan_revision(db, book_id)
    assert plan["affected_count"] >= 1
    assert plan["semantic_count"] == 0
    assert plan["cosmetic_count"] >= 1
    assert plan["changed_terms"][0]["kind"] == "cosmetic"

    result = apply_revision(db, book_id)
    assert result["renamed"] >= 1
    assert result["marked_stale"] == 0

    with db.read_conn() as conn:
        row = conn.execute(
            "SELECT trans_text, stale, glossary_rev_used FROM paragraphs WHERE book_id = ? AND src_text LIKE '%林枫%' LIMIT 1",
            (book_id,),
        ).fetchone()
        assert "Lin Feng" in row["trans_text"]
        assert "LinFeng" not in row["trans_text"]
        assert row["stale"] == 0
        assert row["glossary_rev_used"] == plan["glossary_rev"]

        revisions = conn.execute(
            "SELECT text, stage FROM paragraph_revisions WHERE book_id = ?", (book_id,)
        ).fetchall()
        assert revisions
        assert "LinFeng" in revisions[0]["text"]
        assert revisions[0]["stage"] == "cosmetic_revision"


def test_semantic_change_marks_stale_and_keeps_text(tmp_path: Path) -> None:
    db, book_id = _seed_book(tmp_path)
    with db.write_conn() as conn:
        conn.execute(
            "INSERT INTO glossary (book_id, src_term, en_term, category, gender_pronoun, source) VALUES (?, '林枫', 'Lin Feng', 'character', 'he/him', 'user')",
            (book_id,),
        )
        term_id = conn.execute("SELECT id FROM glossary WHERE src_term = '林枫'").fetchone()["id"]

    with db.write_conn() as conn:
        record_glossary_change(
            conn, book_id, term_id, "林枫", "update", [("gender_pronoun", "he/him", "she/her")]
        )
        conn.execute("UPDATE glossary SET gender_pronoun = 'she/her' WHERE id = ?", (term_id,))

    plan = plan_revision(db, book_id)
    assert plan["semantic_count"] >= 1

    result = apply_revision(db, book_id)
    assert result["marked_stale"] >= 1
    with db.read_conn() as conn:
        row = conn.execute(
            "SELECT trans_text, stale FROM paragraphs WHERE book_id = ? AND src_text LIKE '%林枫%' LIMIT 1",
            (book_id,),
        ).fetchone()
        # Stale is a flag: the old translation stays until the worker replaces it.
        assert "Azure Cloud Sect" in row["trans_text"]
        assert row["stale"] == 1


def test_manual_override_is_never_rewritten(tmp_path: Path) -> None:
    db, book_id = _seed_book(tmp_path)
    with db.write_conn() as conn:
        conn.execute(
            "INSERT INTO glossary (book_id, src_term, en_term, category, source) VALUES (?, '林枫', 'LinFeng', 'character', 'user')",
            (book_id,),
        )
        term_id = conn.execute("SELECT id FROM glossary WHERE src_term = '林枫'").fetchone()["id"]
        conn.execute(
            "UPDATE paragraphs SET manual_override = 'Hand-edited LinFeng line.' WHERE book_id = ? AND src_text LIKE '%林枫%'",
            (book_id,),
        )
        record_glossary_change(
            conn, book_id, term_id, "林枫", "update", [("en_term", "LinFeng", "Lin Feng")]
        )
        conn.execute("UPDATE glossary SET en_term = 'Lin Feng' WHERE id = ?", (term_id,))

    apply_revision(db, book_id)
    with db.read_conn() as conn:
        row = conn.execute(
            "SELECT manual_override, trans_text FROM paragraphs WHERE book_id = ? AND src_text LIKE '%林枫%' LIMIT 1",
            (book_id,),
        ).fetchone()
        assert row["manual_override"] == "Hand-edited LinFeng line."
        assert "LinFeng" in row["trans_text"]
        # No revision row is written for a paragraph we refuse to touch.
        count = conn.execute(
            "SELECT COUNT(*) FROM paragraph_revisions WHERE book_id = ?", (book_id,)
        ).fetchone()[0]
        assert count == 0


def test_revision_plan_respects_the_cap(tmp_path: Path) -> None:
    db, book_id = _seed_book(tmp_path)
    with db.write_conn() as conn:
        conn.execute(
            "INSERT INTO glossary (book_id, src_term, en_term, category, source) VALUES (?, '林枫', 'Li Mu', 'character', 'user')",
            (book_id,),
        )
        term_id = conn.execute("SELECT id FROM glossary WHERE src_term = '林枫'").fetchone()["id"]
        record_glossary_change(
            conn, book_id, term_id, "林枫", "update", [("en_term", "Li Mu", "Lin Feng")]
        )

    plan = plan_revision(db, book_id, limit=1)
    assert plan["affected_count"] == 1
    assert plan["capped"] is True


def test_revision_plan_is_empty_without_glossary_edits(tmp_path: Path) -> None:
    db, book_id = _seed_book(tmp_path)
    plan = plan_revision(db, book_id)
    assert plan["changed_terms"] == []
    assert plan["can_apply"] is False


def test_style_sheet_defaults_and_overrides(tmp_path: Path, monkeypatch: Any) -> None:
    db = Database(tmp_path / "style.db")
    db.init_schema()
    book_id = ingest_epub_to_db(db, _build_epub(tmp_path / "style.epub"))
    monkeypatch.setattr(app_state, "db", db)
    monkeypatch.setattr(app_state.worker, "db", db)

    with _api_client() as client:
        style = client.get(f"/api/glossary/{book_id}/style").json()["style"]
        assert style == {
            "honorific_policy": "keep",
            "term_treatment": "keep",
            "spelling": "US",
            "name_order": "western",
        }
        updated = client.patch(
            f"/api/glossary/{book_id}/style",
            json={
                "spelling": "UK",
                "name_order": "original",
                "honorific_policy": "localize",
                "term_treatment": "explain",
            },
        ).json()["style"]
        assert updated["spelling"] == "UK"
        assert updated["name_order"] == "original"

        with db.read_conn() as conn:
            book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        assert normalize_style(dict(book))["honorific_policy"] == "localize"
        assert book["honorifics_mode"] == "localize"

    instructions = style_instructions(updated)
    assert "UK English" in instructions
    assert "original family-name-first order" in instructions


def test_upsert_then_delete_records_semantic_revision(tmp_path: Path, monkeypatch: Any) -> None:
    db = Database(tmp_path / "delete.db")
    db.init_schema()
    book_id = ingest_epub_to_db(db, _build_epub(tmp_path / "delete.epub"))
    monkeypatch.setattr(app_state, "db", db)
    monkeypatch.setattr(app_state.worker, "db", db)

    with _api_client() as client:
        term = client.post(
            f"/api/glossary/{book_id}",
            json={"src_term": "林枫", "en_term": "Lin Feng", "category": "character"},
        ).json()
        before = client.get(f"/api/glossary/{book_id}/revisions").json()["glossary_rev"]
        client.delete(f"/api/glossary/item/{term['id']}")
        after = client.get(f"/api/glossary/{book_id}/revisions").json()
    assert after["glossary_rev"] == before + 1
    assert any(e["action"] == "delete" for e in after["entries"])


def test_readiness_reports_stale_and_final_snapshot_blocks(tmp_path: Path) -> None:
    db, book_id = _seed_book(tmp_path)
    with db.write_conn() as conn:
        conn.execute(
            "UPDATE paragraphs SET stale = 1 WHERE book_id = ? AND src_text LIKE '%林枫%'",
            (book_id,),
        )
        conn.execute("UPDATE books SET glossary_rev = 7 WHERE id = ?", (book_id,))

    readiness = chapter_readiness(db, book_id, 1, 2)
    assert readiness["totals"]["stale"] >= 1

    # Early snapshots still work: stale text is old, not missing.
    early = build_snapshot(
        db, book_id, "early", 1, 2, allow_errors=False, output_dir=tmp_path / "early"
    )
    assert early["glossary_rev"] == 7

    import pytest

    with pytest.raises(SnapshotBlocked):
        build_snapshot(db, book_id, "final", 1, 2, output_dir=tmp_path / "final")


class _StaleLLM:
    async def chat_json(self, system_prompt: str, user_prompt: str, schema: dict[str, Any], **_kw: Any):
        idx = user_prompt.find('{"paragraphs":')
        payload = json.loads(user_prompt[idx:])
        translations = [
            {
                "id": p["id"],
                "en": "She stood before the Azure Cloud Sect gate and raised her head.",
            }
            for p in payload["paragraphs"]
        ]
        from app.llm.client import CompletionResult

        return {"translations": translations}, CompletionResult("{}", 24, 0.2, 60.0)

    async def chat_text(self, *_a: Any, **_kw: Any):
        from app.llm.client import CompletionResult

        return CompletionResult("Chapter One", 8, 0.1, 80.0)


async def test_worker_re_translates_stale_paragraphs_after_pending_work(
    tmp_path: Path, monkeypatch: Any
) -> None:
    db, book_id = _seed_book(tmp_path)
    with db.write_conn() as conn:
        conn.execute("UPDATE paragraphs SET status = 'done' WHERE book_id = ?", (book_id,))
        conn.execute("UPDATE books SET status = 'paused' WHERE id = ?", (book_id,))
        conn.execute(
            """
            UPDATE paragraphs SET stale = 1
            WHERE book_id = ? AND src_text LIKE '%林枫%'
            """,
            (book_id,),
        )

    mgr = LlamaServerManager()
    mgr.config.external_base_url = "http://127.0.0.1:9999"
    worker = TranslationWorker(db, mgr, EventBus())
    fake = _StaleLLM()
    monkeypatch.setattr(worker, "_ensure_llm", lambda _book: asyncio.sleep(0, result=fake))

    await worker.start_book(book_id)
    assert worker._task is not None
    await worker._task

    with db.read_conn() as conn:
        row = conn.execute(
            "SELECT trans_text, stale, status, glossary_rev_used, pipeline_rev FROM paragraphs WHERE book_id = ? AND src_text LIKE '%林枫%' LIMIT 1",
            (book_id,),
        ).fetchone()
        assert row["stale"] == 0
        assert row["status"] in ("done", "qa_flagged")
        assert "She stood" in row["trans_text"]
        assert row["glossary_rev_used"] >= 0
        assert row["pipeline_rev"] != ""

        revisions = conn.execute(
            "SELECT text, stage FROM paragraph_revisions WHERE book_id = ?", (book_id,)
        ).fetchall()
        assert any("LinFeng stood" in r["text"] for r in revisions)
        assert any(r["stage"] == "revision" for r in revisions)

        book = conn.execute("SELECT status FROM books WHERE id = ?", (book_id,)).fetchone()
        assert book["status"] == "completed"
