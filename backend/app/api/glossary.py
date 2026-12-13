from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.deps import app_state
from app.glossary_revisions import (
    DEFAULT_REVISION_LIMIT,
    apply_revision,
    normalize_style,
    plan_revision,
    record_glossary_change,
    revision_history,
    style_update,
)
from app.llm.client import LocalLLMClient
from app.translator.scout import run_entity_scout

router = APIRouter(prefix="/api/glossary", tags=["glossary"])

# Fields that a user can edit and that a revision may act on.
_TEXT_FIELDS = (
    "en_term",
    "reading",
    "category",
    "gender_pronoun",
    "notes",
    "speech_style",
    "relationships",
    "name_variants",
)


class GlossaryUpsertRequest(BaseModel):
    src_term: str
    en_term: str
    reading: str | None = None
    category: str = "term"
    gender_pronoun: str | None = None
    notes: str = ""
    locked: bool = True
    speech_style: str | None = None
    relationships: str = ""
    name_variants: str = ""


class GlossaryPatchRequest(BaseModel):
    en_term: str | None = None
    reading: str | None = None
    category: str | None = None
    gender_pronoun: str | None = None
    notes: str | None = None
    locked: bool | None = None
    speech_style: str | None = None
    relationships: str | None = None
    name_variants: str | None = None


class ScoutRequest(BaseModel):
    chapter_start: int = 1
    chapter_end: int = 3


class GlossaryImportRequest(BaseModel):
    terms: list[GlossaryUpsertRequest]


class StylePatchRequest(BaseModel):
    honorific_policy: str | None = None
    term_treatment: str | None = None
    spelling: str | None = None
    name_order: str | None = None


class RevisionRequest(BaseModel):
    since_rev: int | None = 0
    limit: int = DEFAULT_REVISION_LIMIT
    mode: str = "all"


def _virtual_row(**overrides: Any) -> dict[str, Any]:
    base = {name: None for name in _TEXT_FIELDS}
    base.update({"id": None, "locked": 0})
    base.update(overrides)
    return base


def _diff_fields(before: dict[str, Any], after: dict[str, Any]) -> list[tuple[str, Any, Any]]:
    return [
        (name, before.get(name), after.get(name))
        for name in _TEXT_FIELDS
        if (before.get(name) or "") != (after.get(name) or "")
    ]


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
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book:
            raise HTTPException(status_code=404, detail="Book not found")
        terms = [dict(r) for r in conn.execute(sql, params).fetchall()]
        ruby_hints = [
            dict(r)
            for r in conn.execute(
                "SELECT surface, reading, occurrences FROM ruby_hints WHERE book_id = ? ORDER BY occurrences DESC LIMIT 50",
                (book_id,),
            ).fetchall()
        ]
    return {
        "terms": terms,
        "ruby_hints": ruby_hints,
        "glossary_rev": book["glossary_rev"],
        "style": normalize_style(dict(book)),
    }


@router.post("/{book_id}")
def upsert_glossary_term(book_id: int, body: GlossaryUpsertRequest) -> dict[str, Any]:
    src_term = body.src_term.strip()
    with app_state.db.write_conn() as conn:
        book = conn.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book:
            raise HTTPException(status_code=404, detail="Book not found")
        before_row = conn.execute(
            "SELECT * FROM glossary WHERE book_id = ? AND src_term = ?",
            (book_id, src_term),
        ).fetchone()
        before = dict(before_row) if before_row else _virtual_row()

        conn.execute(
            """
            INSERT INTO glossary
                (book_id, src_term, reading, en_term, category, gender_pronoun, notes,
                 locked, source, speech_style, relationships, name_variants)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'user', ?, ?, ?)
            ON CONFLICT(book_id, src_term) DO UPDATE SET
                reading = COALESCE(excluded.reading, glossary.reading),
                en_term = excluded.en_term,
                category = excluded.category,
                gender_pronoun = excluded.gender_pronoun,
                notes = excluded.notes,
                locked = excluded.locked,
                source = 'user',
                speech_style = COALESCE(excluded.speech_style, glossary.speech_style),
                relationships = excluded.relationships,
                name_variants = excluded.name_variants
            """,
            (
                book_id,
                src_term,
                body.reading,
                body.en_term.strip(),
                body.category,
                body.gender_pronoun,
                body.notes,
                1 if body.locked else 0,
                body.speech_style,
                body.relationships,
                body.name_variants,
            ),
        )
        row = conn.execute(
            "SELECT * FROM glossary WHERE book_id = ? AND src_term = ?",
            (book_id, src_term),
        ).fetchone()
        after = dict(row)
        changes = _diff_fields(before, after)
        record_glossary_change(
            conn,
            book_id,
            after["id"],
            src_term,
            "update" if before_row else "create",
            changes,
        )
        after = dict(
            conn.execute("SELECT * FROM glossary WHERE id = ?", (after["id"],)).fetchone()
        )
    return after


@router.patch("/item/{term_id}")
def patch_glossary_term(term_id: int, body: GlossaryPatchRequest) -> dict[str, Any]:
    provided = body.model_fields_set
    with app_state.db.write_conn() as conn:
        row = conn.execute("SELECT * FROM glossary WHERE id = ?", (term_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Term not found")
        before = dict(row)
        updates: dict[str, Any] = {}
        for name in _TEXT_FIELDS:
            if name not in provided:
                continue
            value = getattr(body, name)
            if name in ("en_term", "category"):
                # Never write an empty required value: ignore the edit instead.
                if value is None or not str(value).strip():
                    continue
                value = str(value).strip()
            elif name in ("notes", "relationships", "name_variants"):
                value = "" if value is None else str(value).strip()
            updates[name] = value
        if body.locked is not None:
            updates["locked"] = 1 if body.locked else 0

        if updates:
            assignments = ", ".join(f"{name} = ?" for name in updates)
            conn.execute(
                f"UPDATE glossary SET {assignments}, source = 'user' WHERE id = ?",
                (*updates.values(), term_id),
            )
        updated = conn.execute("SELECT * FROM glossary WHERE id = ?", (term_id,)).fetchone()
        after = dict(updated)
        record_glossary_change(
            conn,
            after["book_id"],
            term_id,
            after["src_term"],
            "update",
            _diff_fields(before, after),
        )
        after = dict(
            conn.execute("SELECT * FROM glossary WHERE id = ?", (term_id,)).fetchone()
        )
    return after


@router.delete("/item/{term_id}")
def delete_glossary_term(term_id: int) -> dict[str, int]:
    with app_state.db.write_conn() as conn:
        row = conn.execute("SELECT * FROM glossary WHERE id = ?", (term_id,)).fetchone()
        if row:
            conn.execute("DELETE FROM glossary WHERE id = ?", (term_id,))
            record_glossary_change(
                conn,
                row["book_id"],
                term_id,
                row["src_term"],
                "delete",
                [("en_term", row["en_term"], None), ("category", row["category"], None)],
            )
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


@router.get("/{book_id}/revisions")
def glossary_revisions(book_id: int, limit: int = 100) -> dict[str, Any]:
    return revision_history(app_state.db, book_id, max(1, min(500, limit)))


@router.get("/{book_id}/revision-plan")
def revision_plan(book_id: int, since_rev: int = 0, limit: int = DEFAULT_REVISION_LIMIT) -> dict[str, Any]:
    try:
        return plan_revision(
            app_state.db,
            book_id,
            since_rev=since_rev,
            limit=max(1, min(2000, limit)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{book_id}/revision")
def run_revision(book_id: int, body: RevisionRequest) -> dict[str, Any]:
    mode = body.mode if body.mode in ("all", "cosmetic", "semantic") else "all"
    try:
        result = apply_revision(
            app_state.db,
            book_id,
            since_rev=body.since_rev,
            limit=max(1, min(2000, body.limit)),
            mode=mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return result


@router.get("/{book_id}/style")
def get_style(book_id: int) -> dict[str, Any]:
    with app_state.db.read_conn() as conn:
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book:
            raise HTTPException(status_code=404, detail="Book not found")
        style = normalize_style(dict(book))
    return {"book_id": book_id, "style": style}


@router.patch("/{book_id}/style")
def patch_style(book_id: int, body: StylePatchRequest) -> dict[str, Any]:
    patch = {k: v for k, v in body.model_dump().items() if k in body.model_fields_set}
    with app_state.db.write_conn() as conn:
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book:
            raise HTTPException(status_code=404, detail="Book not found")
        settings = app_state.db.parse_json_field(book["settings_json"], {})
        settings = style_update(settings, patch)
        honorifics = book["honorifics_mode"]
        if patch.get("honorific_policy") in ("keep", "localize", "drop"):
            honorifics = patch["honorific_policy"]
        conn.execute(
            """
            UPDATE books
            SET settings_json = ?, honorifics_mode = ?, updated_at = datetime('now')
            WHERE id = ?
            """,
            (json.dumps(settings), honorifics, book_id),
        )
        updated = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        style = normalize_style(dict(updated))
    return {"book_id": book_id, "style": style}
