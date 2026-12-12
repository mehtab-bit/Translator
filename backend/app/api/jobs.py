from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.deps import app_state
from app.llm.server_mgr import LlamaServerManager

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


class RequeueRequest(BaseModel):
    mode: str = "qa_flagged"  # 'qa_flagged' | 'chapter_range' | 'all'
    chapter_start: int | None = None
    chapter_end: int | None = None


@router.post("/{book_id}/start")
async def start_job(book_id: int) -> dict[str, Any]:
    assert app_state.worker is not None
    with app_state.db.read_conn() as conn:
        row = conn.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Book not found")
    try:
        await app_state.worker.start_book(book_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "running", "book_id": book_id}


@router.post("/pause")
async def pause_job() -> dict[str, str]:
    assert app_state.worker is not None
    app_state.worker.request_pause()
    return {"status": "pausing"}


@router.post("/{book_id}/requeue")
def requeue_paragraphs(book_id: int, body: RequeueRequest) -> dict[str, Any]:
    with app_state.db.write_conn() as conn:
        if body.mode == "qa_flagged":
            cur = conn.execute(
                """
                UPDATE paragraphs
                SET status = 'pending', qa_flags_json = '[]', retry_count = 0, updated_at = datetime('now')
                WHERE book_id = ? AND status IN ('qa_flagged', 'error')
                """,
                (book_id,),
            )
        elif body.mode == "chapter_range":
            c_start = body.chapter_start or 1
            c_end = body.chapter_end or c_start
            cur = conn.execute(
                """
                UPDATE paragraphs
                SET status = 'pending', qa_flags_json = '[]', retry_count = 0, updated_at = datetime('now')
                WHERE book_id = ?
                  AND status != 'skipped'
                  AND chapter_id IN (
                      SELECT id FROM chapters WHERE book_id = ? AND chapter_index BETWEEN ? AND ?
                  )
                """,
                (book_id, book_id, c_start, c_end),
            )
        elif body.mode == "all":
            cur = conn.execute(
                """
                UPDATE paragraphs
                SET status = 'pending', qa_flags_json = '[]', retry_count = 0, updated_at = datetime('now')
                WHERE book_id = ? AND status != 'skipped'
                """,
                (book_id,),
            )
        else:
            raise HTTPException(status_code=400, detail="Invalid requeue mode")

        affected = cur.rowcount
        conn.execute(
            """
            UPDATE chapters SET status = 'pending'
            WHERE id IN (SELECT DISTINCT chapter_id FROM paragraphs WHERE book_id = ? AND status = 'pending')
            """,
            (book_id,),
        )
        conn.execute("UPDATE books SET status = 'paused' WHERE id = ? AND status = 'completed'", (book_id,))

    app_state.db.refresh_book_counts(book_id)
    app_state.db.log_job(book_id, "info", f"Re-queued {affected} paragraphs ({body.mode}).")
    return {"requeued": affected}


@router.get("/{book_id}/logs")
def get_logs(book_id: int, limit: int = 80) -> list[dict[str, Any]]:
    with app_state.db.read_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs_log WHERE book_id = ? ORDER BY id DESC LIMIT ?",
            (book_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


@router.get("/stream")
async def stream_events() -> StreamingResponse:
    q = app_state.bus.subscribe()

    async def event_gen() -> AsyncIterator[str]:
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=4.0)
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'], ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    gpu = await asyncio.to_thread(LlamaServerManager.get_gpu_stats)
                    hb = {
                        "active_book_id": app_state.worker.active_book_id if app_state.worker else None,
                        "tps": app_state.worker.last_tps if app_state.worker else 0.0,
                        "pausing": app_state.worker.is_pausing() if app_state.worker else False,
                        "gpu": gpu,
                    }
                    yield f"event: heartbeat\ndata: {json.dumps(hb)}\n\n"
        finally:
            app_state.bus.unsubscribe(q)

    return StreamingResponse(event_gen(), media_type="text/event-stream")
