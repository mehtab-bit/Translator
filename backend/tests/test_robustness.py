from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from app.db import Database
from app.epub.parser import ingest_epub_to_db
from app.llm.client import CompletionResult
from app.llm.server_mgr import LlamaServerManager
from app.translator.pipeline import EventBus, TranslationWorker


def _make_worker(tmp_path: Path, make_chinese_br_epub) -> tuple[Database, TranslationWorker, int]:
    db = Database(tmp_path / "robust.db")
    db.init_schema()
    epub = make_chinese_br_epub(tmp_path / "cn.epub")
    book_id = ingest_epub_to_db(db, epub)

    mgr = LlamaServerManager()
    mgr.config.external_base_url = "http://127.0.0.1:9999"  # skip subprocess launch
    worker = TranslationWorker(db, mgr, EventBus())
    return db, worker, book_id


def test_backup_creates_valid_sqlite_copy(tmp_path: Path) -> None:
    db = Database(tmp_path / "backup.db")
    db.init_schema()
    backup = db.backup(keep=2)
    assert backup is not None and backup.exists()
    assert backup.parent.name == "backups"
    # The copy must be openable and contain the schema.
    import sqlite3

    with sqlite3.connect(str(backup)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"books", "paragraphs", "glossary"} <= tables


def test_refresh_counts_includes_flagged_paragraphs(tmp_path: Path) -> None:
    db = Database(tmp_path / "counts.db")
    db.init_schema()
    with db.write_conn() as conn:
        book_id = conn.execute(
            """
            INSERT INTO books (title_src, source_lang, genre_preset, epub_path, opf_path)
            VALUES ('book', 'zh', 'zh_cultivation', 'x.epub', 'package.opf')
            """
        ).lastrowid
        chapter_id = conn.execute(
            """
            INSERT INTO chapters (book_id, chapter_index, spine_href, title_src)
            VALUES (?, 1, 'ch1.xhtml', 'Chapter 1')
            """,
            (book_id,),
        ).lastrowid
        for index, status in enumerate(("done", "qa_flagged", "error"), start=1):
            conn.execute(
                """
                INSERT INTO paragraphs
                    (book_id, chapter_id, para_index, spine_href, node_xpath, raw_html, src_text,
                     src_clean_text, trans_text, status)
                VALUES (?, ?, ?, 'ch1.xhtml', ?, '<p>x</p>', '源', '源', 'en', ?)
                """,
                (book_id, chapter_id, index, f"//p[{index}]", status),
            )

    counts = db.refresh_book_counts(book_id)
    assert counts["total_paras"] == 3
    assert counts["done_paras"] == 2  # done + qa_flagged count as processed
    assert counts["flagged_paras"] == 1


async def test_request_pause_is_non_blocking_and_pauses_cleanly(
    tmp_path: Path, monkeypatch: Any, make_chinese_br_epub
) -> None:
    db, worker, book_id = _make_worker(tmp_path, make_chinese_br_epub)

    async def fake_ensure(_book: Any):
        class _Fake:
            async def chat_json(self, *args: Any, **kwargs: Any):
                await asyncio.sleep(0.01)
                return {"translations": []}, CompletionResult("{}", 1, 0.01, 1.0)

            async def chat_text(self, *args: Any, **kwargs: Any):
                return CompletionResult("summary", 1, 0.01, 1.0)

        return _Fake()

    monkeypatch.setattr(worker, "_ensure_llm", fake_ensure)

    t0 = time.perf_counter()
    await worker.start_book(book_id)
    worker.request_pause()
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5
    assert worker._task is not None
    await worker._task

    with db.read_conn() as conn:
        status = conn.execute("SELECT status FROM books WHERE id = ?", (book_id,)).fetchone()["status"]
    assert status == "paused"


async def test_repeated_whole_batch_failure_stops_without_poisoning_paragraphs(
    tmp_path: Path, monkeypatch: Any, make_chinese_br_epub
) -> None:
    db, worker, book_id = _make_worker(tmp_path, make_chinese_br_epub)
    worker.max_consecutive_batch_failures = 1
    worker.backup_every_batches = 0

    class _BrokenLLM:
        async def chat_json(self, *args: Any, **kwargs: Any):
            raise RuntimeError("server unavailable")

        async def chat_text(self, *args: Any, **kwargs: Any):
            raise RuntimeError("server unavailable")

    async def fake_ensure(_book: Any):
        return _BrokenLLM()

    monkeypatch.setattr(worker, "_ensure_llm", fake_ensure)

    await worker.start_book(book_id)
    assert worker._task is not None
    await worker._task

    with db.read_conn() as conn:
        status = conn.execute("SELECT status FROM books WHERE id = ?", (book_id,)).fetchone()["status"]
        pending = conn.execute(
            "SELECT COUNT(*) AS n FROM paragraphs WHERE book_id = ? AND status = 'pending'",
            (book_id,),
        ).fetchone()["n"]
        errors = conn.execute(
            "SELECT COUNT(*) AS n FROM paragraphs WHERE book_id = ? AND status = 'error'",
            (book_id,),
        ).fetchone()["n"]

    assert status == "error"
    assert pending > 0  # failed batch is retried on resume instead of being lost
    assert errors == 0


def test_consistency_replacements_are_safe_and_applied(tmp_path: Path) -> None:
    from app.translator.consistency import (
        apply_pairs_to_text,
        apply_replacements_to_db,
        is_safe_pair,
        sanitize_replacements,
    )

    # Same proper noun modulo spacing/case is allowed.
    assert is_safe_pair("LinFeng", "Lin Feng")
    assert is_safe_pair("Qing Yun Sect", "Qingyun Sect")
    # Meaning changes, ordinary words, and CJK are rejected.
    assert not is_safe_pair("Lin Feng", "Lin Hai")
    assert not is_safe_pair("he", "she")
    assert not is_safe_pair("林枫", "Lin Feng")
    assert not is_safe_pair("Lin Feng", "Lin Feng")

    pairs = sanitize_replacements(
        [
            {"from": "LinFeng", "to": "Lin Feng"},
            {"from": "he", "to": "she"},
            {"from": "Lin Feng", "to": "Lin Hai"},
        ]
    )
    assert pairs == [("LinFeng", "Lin Feng")]

    text = "LinFeng walked in. LinFeng's sword hummed."
    assert apply_pairs_to_text(text, pairs) == "Lin Feng walked in. Lin Feng's sword hummed."

    db = Database(tmp_path / "consistency.db")
    db.init_schema()
    with db.write_conn() as conn:
        book_id = conn.execute(
            "INSERT INTO books (title_src, source_lang, genre_preset, epub_path, opf_path) "
            "VALUES ('b', 'zh', 'zh_cultivation', 'x.epub', 'package.opf')"
        ).lastrowid
        chapter_id = conn.execute(
            "INSERT INTO chapters (book_id, chapter_index, spine_href, title_src) "
            "VALUES (?, 1, 'ch1.xhtml', 'Chapter 1')",
            (book_id,),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO paragraphs
                (book_id, chapter_id, para_index, spine_href, node_xpath, raw_html, src_text,
                 src_clean_text, trans_text, status)
            VALUES (?, ?, 1, 'ch1.xhtml', '//p[1]', '<p>x</p>', '源', '源', ?, 'done')
            """,
            (book_id, chapter_id, "LinFeng drew his sword."),
        )
        conn.execute(
            """
            INSERT INTO paragraphs
                (book_id, chapter_id, para_index, spine_href, node_xpath, raw_html, src_text,
                 src_clean_text, trans_text, status)
            VALUES (?, ?, 2, 'ch1.xhtml', '//p[2]', '<p>x</p>', '源', '源', ?, 'done')
            """,
            (book_id, chapter_id, "safe text"),
        )

    changed = apply_replacements_to_db(db, pairs, chapter_id=chapter_id)
    assert changed == 1
    with db.read_conn() as conn:
        rows = {
            r["para_index"]: r["trans_text"]
            for r in conn.execute("SELECT para_index, trans_text FROM paragraphs WHERE chapter_id = ?", (chapter_id,))
        }
    assert rows[1] == "Lin Feng drew his sword."
    assert rows[2] == "safe text"


async def test_critic_fix_is_applied(
    tmp_path: Path, monkeypatch: Any, make_chinese_br_epub
) -> None:
    import re

    db, worker, book_id = _make_worker(tmp_path, make_chinese_br_epub)
    worker.backup_every_batches = 0

    with db.read_conn() as conn:
        target = conn.execute(
            "SELECT id FROM paragraphs WHERE book_id = ? AND src_clean_text LIKE '%炼气期%'",
            (book_id,),
        ).fetchone()
    assert target is not None
    target_id = target["id"]

    clean_draft = (
        "Senior Brother nodded and walked through the mountain gate, "
        "the Qi Condensation and spiritual Qi calm within him."
    )
    fixed = (
        "Lin Feng stepped through the mountain gate, Qi Condensation and spiritual Qi "
        "drifting around him like morning mist."
    )
    seen: list[str] = []

    class _CriticLLM:
        async def chat_json(
            self, sys_p: str, usr_p: str, schema: Any, schema_name: str = "", **kwargs: Any
        ):
            seen.append(schema_name)
            if schema_name == "title_trans":
                return {"translations": [{"id": 0, "en": "Chapter 1: First Steps"}]}, CompletionResult("{}", 1, 0.01, 1.0)
            if schema_name == "batch_translation":
                ids = [int(m) for m in re.findall(r'"id":\s*(\d+)', usr_p)]
                items = [{"id": pid, "en": clean_draft} for pid in ids]
                return {"translations": items}, CompletionResult("{}", 1, 0.01, 1.0)
            if schema_name == "critic":
                return {
                    "issues": [
                        {"id": target_id, "categories": ["unnatural"], "fixed_en": fixed}
                    ]
                }, CompletionResult("{}", 1, 0.01, 1.0)
            return {"translations": [], "replacements": [], "titles": []}, CompletionResult("{}", 1, 0.01, 1.0)

        async def chat_text(self, *args: Any, **kwargs: Any):
            return CompletionResult("summary", 1, 0.01, 1.0)

    async def fake_ensure(_book: Any):
        return _CriticLLM()

    monkeypatch.setattr(worker, "_ensure_llm", fake_ensure)

    await worker.start_book(book_id)
    assert worker._task is not None
    await worker._task

    assert "critic" in seen
    with db.read_conn() as conn:
        row = conn.execute(
            "SELECT trans_text, status FROM paragraphs WHERE id = ?", (target_id,)
        ).fetchone()
    assert "morning mist" in row["trans_text"]
    assert row["status"] == "done"



async def test_single_failed_paragraph_is_requeued_then_finalized(
    tmp_path: Path, monkeypatch: Any, make_chinese_br_epub
) -> None:
    import re

    db, worker, book_id = _make_worker(tmp_path, make_chinese_br_epub)
    worker.backup_every_batches = 0
    monkeypatch.setattr("app.translator.pipeline.MAX_PARAGRAPH_RETRIES", 1)

    with db.read_conn() as conn:
        target_id = conn.execute(
            "SELECT id FROM paragraphs WHERE book_id = ? ORDER BY para_index LIMIT 1",
            (book_id,),
        ).fetchone()["id"]

    calls = {"n": 0}

    class _PartialLLM:
        async def chat_json(
            self, sys_p: str, usr_p: str, schema: Any, schema_name: str = "", **kwargs: Any
        ):
            calls["n"] += 1
            ids = [int(m) for m in re.findall(r'"id":\s*(\d+)', usr_p)]
            items = [{"id": i, "en": f"English text for paragraph {i}."} for i in ids if i != target_id]
            return {"translations": items}, CompletionResult("{}", 1, 0.01, 1.0)

        async def chat_text(self, *args: Any, **kwargs: Any):
            return CompletionResult("summary", 1, 0.01, 1.0)

    async def fake_ensure(_book: Any):
        return _PartialLLM()

    monkeypatch.setattr(worker, "_ensure_llm", fake_ensure)

    await worker.start_book(book_id)
    assert worker._task is not None
    await worker._task

    with db.read_conn() as conn:
        book_status = conn.execute(
            "SELECT status FROM books WHERE id = ?", (book_id,)
        ).fetchone()["status"]
        target = conn.execute(
            "SELECT status, retry_count FROM paragraphs WHERE id = ?", (target_id,)
        ).fetchone()
        pending = conn.execute(
            "SELECT COUNT(*) AS n FROM paragraphs WHERE book_id = ? AND status = 'pending'",
            (book_id,),
        ).fetchone()["n"]

    assert book_status == "completed"
    assert pending == 0
    assert target["status"] == "error"
    assert target["retry_count"] >= 1
    # The worker must stop retrying instead of looping forever on a poisoned paragraph.
    assert calls["n"] < 120

