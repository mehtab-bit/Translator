from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from app.db import Database
from app.epub.parser import ingest_epub_to_db
from app.llm.client import CompletionResult
from app.llm.server_mgr import LlamaServerManager
from app.translator.pipeline import EventBus, TranslationWorker
from app.translator.qa import check_batch_qa


def test_qa_gate_catches_defects() -> None:
    batch = [{"id": 1, "text": "林枫看着天边的云海，心中思绪万千，却终究没有说出一句话来。"}]
    glossary = [{"src_term": "林枫", "en_term": "Lin Feng", "locked": True}]

    ok, flags = check_batch_qa(
        batch,
        [{"id": 1, "en": "Lin Feng gazed at the sea of clouds, lost in thought, yet said nothing."}],
        glossary,
    )
    assert ok and flags == {}

    # CJK leak
    ok2, flags2 = check_batch_qa(batch, [{"id": 1, "en": "Lin Feng looked at 云海."}], glossary)
    assert not ok2 and any("cjk_leak" in f for f in flags2[1])

    # Repetition loop
    ok3, flags3 = check_batch_qa(
        batch,
        [{"id": 1, "en": "Lin Feng sword sword sword sword sword sword sword."}],
        glossary,
    )
    assert not ok3 and "repetition_loop" in flags3[1]

    # Missing ID
    ok4, flags4 = check_batch_qa(batch, [], glossary)
    assert not ok4 and "missing_id" in flags4[1]

    # Glossary miss
    ok5, flags5 = check_batch_qa(
        batch,
        [{"id": 1, "en": "He gazed at the sea of clouds, lost in thought."}],
        glossary,
    )
    assert not ok5 and any("glossary_miss" in f for f in flags5[1])


class _FakeLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def chat_json(self, system_prompt: str, user_prompt: str, schema: dict[str, Any], **_kw: Any):
        self.calls += 1
        import json

        idx = user_prompt.find('{"paragraphs":')
        payload = json.loads(user_prompt[idx:])
        translations = []
        for p in payload["paragraphs"]:
            txt = (
                f"Translated line {p['id']} describing Lin Feng at the Qi Condensation realm "
                f"sensing spiritual Qi while speaking respectfully to Senior Brother at the Azure Cloud Sect gate."
            )
            translations.append({"id": p["id"], "en": txt})
        return {"translations": translations}, CompletionResult("{}", 24, 0.2, 60.0)

    async def chat_text(self, *_a: Any, **_kw: Any) -> CompletionResult:
        return CompletionResult("Lin Feng arrived at the gate.", 8, 0.1, 80.0)


async def test_worker_translates_and_completes(tmp_path: Path, monkeypatch: Any, make_chinese_br_epub) -> None:
    db = Database(tmp_path / "worker.db")
    db.init_schema()
    epub = make_chinese_br_epub(tmp_path / "cn.epub")
    book_id = ingest_epub_to_db(db, epub)

    mgr = LlamaServerManager()
    mgr.config.external_base_url = "http://127.0.0.1:9999"  # skip subprocess launch
    bus = EventBus()
    worker = TranslationWorker(db, mgr, bus)

    fake_llm = _FakeLLM()
    monkeypatch.setattr(worker, "_ensure_llm", lambda _book: asyncio.sleep(0, result=fake_llm))

    await worker.start_book(book_id)
    assert worker._task is not None
    await worker._task

    with db.read_conn() as conn:
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        assert book["status"] == "completed"
        assert book["done_paras"] == book["total_paras"]
        pending = conn.execute(
            "SELECT COUNT(*) FROM paragraphs WHERE book_id = ? AND status = 'pending'", (book_id,)
        ).fetchone()[0]
        assert pending == 0
