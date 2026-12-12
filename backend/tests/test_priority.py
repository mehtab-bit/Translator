from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.deps import app_state
from app.llm.server_mgr import LlamaServerManager
from app.main import app
from app.priority import (
    PriorityError,
    cancel_priority_range,
    create_priority_range,
    list_priority_ranges,
    refresh_priority_ranges,
)
from app.translator.pipeline import EventBus, TranslationWorker


def _make_book(db: Database, chapters: int = 3, paras: int = 2) -> int:
    with db.write_conn() as conn:
        book_id = conn.execute(
            """
            INSERT INTO books (title_src, source_lang, genre_preset, epub_path, opf_path)
            VALUES ('book', 'zh', 'zh_cultivation', 'x.epub', 'package.opf')
            """
        ).lastrowid
        for index in range(1, chapters + 1):
            chapter_id = conn.execute(
                """
                INSERT INTO chapters (book_id, chapter_index, spine_href, title_src)
                VALUES (?, ?, ?, ?)
                """,
                (book_id, index, f"ch{index}.xhtml", f"第{index}章"),
            ).lastrowid
            for para_index in range(paras):
                conn.execute(
                    """
                    INSERT INTO paragraphs
                        (book_id, chapter_id, para_index, spine_href, node_xpath, raw_html,
                         src_text, src_clean_text, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                    """,
                    (
                        book_id,
                        chapter_id,
                        para_index,
                        f"ch{index}.xhtml",
                        f"//p[{para_index}]",
                        f"<p>第{index}章第{para_index}段</p>",
                        f"第{index}章第{para_index}段",
                        f"第{index}章第{para_index}段",
                    ),
                )
    return book_id


def test_priority_range_reranks_pending_rows_only(tmp_path: Path) -> None:
    db = Database(tmp_path / "p.db")
    db.init_schema()
    book_id = _make_book(db)

    with db.write_conn() as conn:
        conn.execute(
            "UPDATE paragraphs SET status = 'done', trans_text = 'x' WHERE book_id = ? AND chapter_id = "
            "(SELECT id FROM chapters WHERE book_id = ? AND chapter_index = 3) AND para_index = 0",
            (book_id, book_id),
        )

    created = create_priority_range(db, book_id, 3, 3)
    assert created["status"] == "active"
    assert created["rank"] == 1
    assert created["pending"] == 1

    with db.read_conn() as conn:
        ranks = conn.execute(
            """
            SELECT c.chapter_index, p.para_index, p.priority_rank, p.status
            FROM paragraphs p JOIN chapters c ON c.id = p.chapter_id
            WHERE p.book_id = ?
            ORDER BY c.chapter_index, p.para_index
            """,
            (book_id,),
        ).fetchall()
    assert [r["priority_rank"] for r in ranks] == [0, 0, 0, 0, 0, 1]
    assert ranks[4]["status"] == "done"  # finished rows keep rank 0

    # A later range wins because ranks increase monotonically.
    second = create_priority_range(db, book_id, 2, 2)
    assert second["rank"] == 2
    with db.read_conn() as conn:
        top = conn.execute(
            """
            SELECT chapter_id, priority_rank FROM paragraphs
            WHERE book_id = ? AND status = 'pending'
            ORDER BY priority_rank DESC, chapter_id ASC, para_index ASC
            LIMIT 1
            """,
            (book_id,),
        ).fetchone()
    assert top["priority_rank"] == 2


def test_priority_range_validation_and_cancel(tmp_path: Path) -> None:
    db = Database(tmp_path / "v.db")
    db.init_schema()
    book_id = _make_book(db)

    with pytest.raises(PriorityError):
        create_priority_range(db, book_id, 2, 1)
    with pytest.raises(PriorityError):
        create_priority_range(db, book_id, 9, 12)
    with pytest.raises(PriorityError):
        create_priority_range(db, 999, 1, 1)

    created = create_priority_range(db, book_id, 2, 3)
    cancelled = cancel_priority_range(db, book_id, created["id"])
    assert cancelled["status"] == "cancelled"

    with db.read_conn() as conn:
        remaining = conn.execute(
            "SELECT COUNT(*) FROM paragraphs WHERE book_id = ? AND priority_rank > 0",
            (book_id,),
        ).fetchone()[0]
    # Cancelling drops the range's rank so normal order resumes.
    assert remaining == 0

    with pytest.raises(PriorityError):
        cancel_priority_range(db, book_id, 424242)


def test_range_completes_when_its_chapters_finish(tmp_path: Path) -> None:
    db = Database(tmp_path / "c.db")
    db.init_schema()
    book_id = _make_book(db)
    created = create_priority_range(db, book_id, 3, 3)

    with db.write_conn() as conn:
        conn.execute(
            """
            UPDATE paragraphs SET status = 'done', trans_text = 'x'
            WHERE chapter_id IN (SELECT id FROM chapters WHERE book_id = ? AND chapter_index = 3)
            """,
            (book_id,),
        )
    refresh_priority_ranges(db, book_id)

    listed = list_priority_ranges(db, book_id)
    assert [r["status"] for r in listed] == ["completed"]
    assert listed[0]["id"] == created["id"]


async def test_worker_translates_priority_range_first(
    tmp_path: Path, monkeypatch: Any
) -> None:
    db = Database(tmp_path / "w.db")
    db.init_schema()
    book_id = _make_book(db)
    create_priority_range(db, book_id, 3, 3)

    mgr = LlamaServerManager()
    mgr.config.external_base_url = "http://127.0.0.1:9999"
    worker = TranslationWorker(db, mgr, EventBus())
    worker.backup_every_batches = 0

    order: list[int] = []

    async def fake_ensure(_book: Any) -> Any:
        class _NoLLM:
            async def chat_json(self, *a: Any, **k: Any) -> Any:
                raise AssertionError("LLM should not be used")

            async def chat_text(self, *a: Any, **k: Any) -> Any:
                return "summary"

        return _NoLLM()

    async def fake_title(_llm: Any, _book: Any, _chapter: Any) -> None:
        return None

    async def fake_chapter_consistency(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def fake_book_consistency(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def fake_batch(
        _llm: Any,
        _book: Any,
        chapter: dict[str, Any],
        batch: list[dict[str, Any]],
        *_args: Any,
        **_kwargs: Any,
    ) -> tuple[list[dict[str, Any]], float]:
        order.append(int(chapter["chapter_index"]))
        return (
            [
                {
                    "id": row["id"],
                    "src_text": row["src_text"],
                    "en_text": f"EN {chapter['chapter_index']}-{row['para_index']}",
                    "polish_text": None,
                    "status": "done",
                    "qa_flags": [],
                    "retry_count": 0,
                    "tokens_out": 10,
                }
                for row in batch
            ],
            35.0,
        )

    monkeypatch.setattr(worker, "_ensure_llm", fake_ensure)
    monkeypatch.setattr(worker, "_translate_chapter_title", fake_title)
    monkeypatch.setattr(worker, "_run_chapter_consistency", fake_chapter_consistency)
    monkeypatch.setattr(worker, "_run_book_consistency", fake_book_consistency)
    monkeypatch.setattr(worker, "_translate_batch_with_retries", fake_batch)

    await worker.start_book(book_id)
    assert worker._task is not None
    await worker._task

    # Chapter 3 jumps the queue, then normal chapter order resumes.
    assert order == [3, 1, 2]

    with db.read_conn() as conn:
        status = conn.execute("SELECT status FROM books WHERE id = ?", (book_id,)).fetchone()[0]
        out_of_order = conn.execute(
            """
            SELECT COUNT(*) FROM paragraphs p JOIN chapters c ON c.id = p.chapter_id
            WHERE p.book_id = ? AND c.chapter_index = 3 AND p.out_of_order = 1
            """,
            (book_id,),
        ).fetchone()[0]
        ranges = conn.execute(
            "SELECT status FROM priority_ranges WHERE book_id = ?", (book_id,)
        ).fetchall()
    assert status == "completed"
    assert out_of_order == 2
    assert [r[0] for r in ranges] == ["completed"]


def test_priority_api_roundtrip(tmp_path: Path, monkeypatch: Any) -> None:
    test_db = Database(tmp_path / "api.db")
    test_db.init_schema()
    monkeypatch.setattr(app_state, "db", test_db)
    monkeypatch.setattr(app_state.worker, "db", test_db)
    book_id = _make_book(test_db)

    with TestClient(app) as client:
        created = client.post(
            f"/api/books/{book_id}/priority-ranges",
            json={"chapter_from": 2, "chapter_to": 3},
        )
        assert created.status_code == 200, created.text
        item = created.json()
        assert item["status"] == "active" and item["pending"] == 4

        listed = client.get(f"/api/books/{book_id}/priority-ranges").json()
        assert [r["id"] for r in listed] == [item["id"]]

        bad = client.post(
            f"/api/books/{book_id}/priority-ranges",
            json={"chapter_from": 4, "chapter_to": 2},
        )
        assert bad.status_code == 400

        deleted = client.delete(f"/api/books/{book_id}/priority-ranges/{item['id']}")
        assert deleted.status_code == 200
        assert deleted.json()["status"] == "cancelled"

        missing = client.delete(f"/api/books/{book_id}/priority-ranges/9999")
        assert missing.status_code == 404
