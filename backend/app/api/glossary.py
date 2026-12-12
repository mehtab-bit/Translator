from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.deps import app_state
from app.llm.client import LocalLLMClient
from app.translator.scout import run_entity_scout

router = APIRouter(prefix="/api/glossary", tags=["glossary"])


class GlossaryUpsertRequest(BaseModel):
    src_term: str
    en_term: str
    reading: str | None = None
    category: str = "term"
    gender_pronoun: str | None = None
    notes: str = ""
    locked: bool = True


class GlossaryPatchRequest(BaseModel):
    en_term: str | None = None
    reading: str | None = None
    category: str | None = None
    gender_pronoun: str | None = None
    notes: str | None = None
    locked: bool | None = None


class ScoutRequest(BaseModel):
    chapter_start: int = 1
    chapter_end: int = 3


class GlossaryImportRequest(BaseModel):
    terms: list[GlossaryUpsertRequest]


@router.get("/{book_id}")
def list_glossary(book_id: int, category: str | None = None, q: str | None = None) -> dict[str, Any]:
    sql = "SELECT * FROM glossary WHERE book_id = ?"
    params: list[Any] = [book_id]
    if category:
        sql += " AND category = ?"
        params.append(category)
    if q:
        sql += " AND (src_term LIKE ? OR en_term LIKE ? OR COALESCE(reading, '') LIKE ?)"
        like = f"%{q}%"
        params.extend([like, like, like])
    sql += " ORDER BY locked DESC, occurrences DESC, id ASC"

    with app_state.db.read_conn() as conn:
        terms = [dict(r) for r in conn.execute(sql, params).fetchall()]
        ruby_hints = [
            dict(r)
            for r in conn.execute(
                "SELECT surface, reading, occurrences FROM ruby_hints WHERE book_id = ? ORDER BY occurrences DESC LIMIT 50",
                (book_id,),
            ).fetchall()
        ]
    return {"terms": terms, "ruby_hints": ruby_hints}


@router.post("/{book_id}")
def upsert_glossary_term(book_id: int, body: GlossaryUpsertRequest) -> dict[str, Any]:
    with app_state.db.write_conn() as conn:
        conn.execute(
            """
            INSERT INTO glossary (book_id, src_term, reading, en_term, category, gender_pronoun, notes, locked, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'user')
            ON CONFLICT(book_id, src_term) DO UPDATE SET
                reading = COALESCE(excluded.reading, glossary.reading),
                en_term = excluded.en_term,
                category = excluded.category,
                gender_pronoun = excluded.gender_pronoun,
                notes = excluded.notes,
                locked = excluded.locked,
                source = 'user'
            """,
            (
                book_id,
                body.src_term.strip(),
                body.reading,
                body.en_term.strip(),
                body.category,
                body.gender_pronoun,
                body.notes,
                1 if body.locked else 0,
            ),
        )
        row = conn.execute(
            "SELECT * FROM glossary WHERE book_id = ? AND src_term = ?",
            (book_id, body.src_term.strip()),
        ).fetchone()
    return dict(row)


@router.patch("/item/{term_id}")
def patch_glossary_term(term_id: int, body: GlossaryPatchRequest) -> dict[str, Any]:
    with app_state.db.write_conn() as conn:
        row = conn.execute("SELECT * FROM glossary WHERE id = ?", (term_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Term not found")
        locked_val = (1 if body.locked else 0) if body.locked is not None else row["locked"]
        conn.execute(
            """
            UPDATE glossary
            SET en_term = COALESCE(?, en_term),
                reading = COALESCE(?, reading),
                category = COALESCE(?, category),
                gender_pronoun = ?,
                notes = COALESCE(?, notes),
                locked = ?,
                source = 'user'
            WHERE id = ?
            """,
            (
                body.en_term,
                body.reading,
                body.category,
                body.gender_pronoun if body.gender_pronoun is not None else row["gender_pronoun"],
                body.notes,
                locked_val,
                term_id,
            ),
        )
        updated = conn.execute("SELECT * FROM glossary WHERE id = ?", (term_id,)).fetchone()
    return dict(updated)


@router.delete("/item/{term_id}")
def delete_glossary_term(term_id: int) -> dict[str, int]:
    with app_state.db.write_conn() as conn:
        conn.execute("DELETE FROM glossary WHERE id = ?", (term_id,))
    return {"deleted": term_id}


@router.post("/{book_id}/scout")
async def scout_terms(book_id: int, body: ScoutRequest) -> dict[str, Any]:
    if not app_state.server_mgr.config.external_base_url and not app_state.server_mgr.is_running():
        models = app_state.server_mgr.list_local_models()
        if not models:
            raise HTTPException(status_code=400, detail="No GGUF models downloaded yet. Download one in System/Models first.")
        await app_state.server_mgr.start(models[0]["name"])

    llm = LocalLLMClient(base_url=app_state.server_mgr.base_url)
    try:
        discovered = await run_entity_scout(
            db=app_state.db,
            llm=llm,
            book_id=book_id,
            chapter_start=body.chapter_start,
            chapter_end=body.chapter_end,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Entity scout failed: {exc}") from exc
    return {"discovered": discovered, "count": len(discovered)}


@router.get("/{book_id}/export")
def export_glossary_json(book_id: int) -> dict[str, Any]:
    with app_state.db.read_conn() as conn:
        rows = conn.execute("SELECT * FROM glossary WHERE book_id = ? ORDER BY id ASC", (book_id,)).fetchall()
    return {"book_id": book_id, "terms": [dict(r) for r in rows]}


@router.post("/{book_id}/import")
def import_glossary_json(book_id: int, body: GlossaryImportRequest) -> dict[str, int]:
    count = 0
    for item in body.terms:
        upsert_glossary_term(book_id, item)
        count += 1
    return {"imported": count}
