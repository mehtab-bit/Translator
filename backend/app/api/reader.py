from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.deps import app_state
from app.llm.client import LocalLLMClient, TRANSLATION_JSON_SCHEMA
from app.translator.prompts import build_polish_messages, build_translation_messages

router = APIRouter(prefix="/api/reader", tags=["reader"])


class ParagraphPatchRequest(BaseModel):
    manual_override: str
    clear_flags: bool = True


class RetranslateParagraphRequest(BaseModel):
    polish_only: bool = False


@router.get("/{book_id}/chapters")
def list_chapters(book_id: int) -> list[dict[str, Any]]:
    with app_state.db.read_conn() as conn:
        rows = conn.execute(
            """
            SELECT c.*,
                (SELECT COUNT(*) FROM paragraphs p WHERE p.chapter_id = c.id AND p.status != 'skipped') AS total_paras,
                (SELECT COUNT(*) FROM paragraphs p WHERE p.chapter_id = c.id AND p.status = 'done') AS done_paras,
                (SELECT COUNT(*) FROM paragraphs p WHERE p.chapter_id = c.id AND p.status = 'qa_flagged') AS flagged_paras
            FROM chapters c
            WHERE c.book_id = ?
            ORDER BY c.chapter_index ASC
            """,
            (book_id,),
        ).fetchall()
    return [dict(r) for r in rows]


@router.get("/{book_id}/chapters/{ch_id}")
def get_chapter_paragraphs(book_id: int, ch_id: int) -> dict[str, Any]:
    with app_state.db.read_conn() as conn:
        ch = conn.execute(
            "SELECT * FROM chapters WHERE id = ? AND book_id = ?", (ch_id, book_id)
        ).fetchone()
        if not ch:
            raise HTTPException(status_code=404, detail="Chapter not found")
        paras = conn.execute(
            "SELECT * FROM paragraphs WHERE chapter_id = ? ORDER BY para_index ASC",
            (ch_id,),
        ).fetchall()

    items = []
    for p in paras:
        d = dict(p)
        d["qa_flags"] = app_state.db.parse_json_field(d.pop("qa_flags_json", "[]"), [])
        d["effective_en"] = app_state.db.effective_translation(p)
        items.append(d)
    return {"chapter": dict(ch), "paragraphs": items}


@router.get("/{book_id}/search")
def search_book(book_id: int, q: str, limit: int = 40) -> list[dict[str, Any]]:
    query = q.strip()
    if not query:
        return []
    with app_state.db.read_conn() as conn:
        try:
            rows = conn.execute(
                """
                SELECT p.id, p.chapter_id, c.chapter_index, c.title_en, c.title_src,
                       p.para_index, p.src_text,
                       COALESCE(p.manual_override, p.polish_text, p.trans_text) AS effective_en
                FROM paragraphs_fts f
                JOIN paragraphs p ON p.id = f.rowid
                JOIN chapters c ON c.id = p.chapter_id
                WHERE p.book_id = ? AND paragraphs_fts MATCH ?
                LIMIT ?
                """,
                (book_id, query, limit),
            ).fetchall()
        except Exception:
            like = f"%{query}%"
            rows = conn.execute(
                """
                SELECT p.id, p.chapter_id, c.chapter_index, c.title_en, c.title_src,
                       p.para_index, p.src_text,
                       COALESCE(p.manual_override, p.polish_text, p.trans_text) AS effective_en
                FROM paragraphs p
                JOIN chapters c ON c.id = p.chapter_id
                WHERE p.book_id = ?
                  AND (p.src_text LIKE ? OR COALESCE(p.manual_override, p.polish_text, p.trans_text, '') LIKE ?)
                LIMIT ?
                """,
                (book_id, like, like, limit),
            ).fetchall()
    return [dict(r) for r in rows]


@router.patch("/paragraphs/{para_id}")
def edit_paragraph(para_id: int, body: ParagraphPatchRequest) -> dict[str, Any]:
    with app_state.db.write_conn() as conn:
        row = conn.execute("SELECT * FROM paragraphs WHERE id = ?", (para_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Paragraph not found")
        new_status = "done" if body.clear_flags else row["status"]
        new_flags = "[]" if body.clear_flags else row["qa_flags_json"]
        conn.execute(
            """
            UPDATE paragraphs
            SET manual_override = ?, status = ?, qa_flags_json = ?, updated_at = datetime('now')
            WHERE id = ?
            """,
            (body.manual_override, new_status, new_flags, para_id),
        )
        book_id = row["book_id"]
    app_state.db.refresh_book_counts(book_id)
    return {"id": para_id, "manual_override": body.manual_override, "status": new_status}


@router.post("/paragraphs/{para_id}/retranslate")
async def retranslate_paragraph(para_id: int, body: RetranslateParagraphRequest) -> dict[str, Any]:
    with app_state.db.read_conn() as conn:
        p = conn.execute("SELECT * FROM paragraphs WHERE id = ?", (para_id,)).fetchone()
        if not p:
            raise HTTPException(status_code=404, detail="Paragraph not found")
        book = conn.execute("SELECT * FROM books WHERE id = ?", (p["book_id"],)).fetchone()
        prev_rows = conn.execute(
            """
            SELECT COALESCE(manual_override, polish_text, trans_text) AS en
            FROM paragraphs
            WHERE chapter_id = ? AND para_index < ? AND COALESCE(manual_override, polish_text, trans_text) IS NOT NULL
            ORDER BY para_index DESC LIMIT 3
            """,
            (p["chapter_id"], p["para_index"]),
        ).fetchall()
        glossary = conn.execute(
            "SELECT src_term, en_term, category, gender_pronoun, notes, locked FROM glossary WHERE book_id = ?",
            (p["book_id"],),
        ).fetchall()

    if not app_state.server_mgr.config.external_base_url and not app_state.server_mgr.is_running():
        models = app_state.server_mgr.list_local_models()
        if not models:
            raise HTTPException(status_code=400, detail="No GGUF models available")
        await app_state.server_mgr.start(models[0]["name"])

    llm = LocalLLMClient(base_url=app_state.server_mgr.base_url)

    if body.polish_only and (p["trans_text"] or p["manual_override"]):
        cur_en = p["manual_override"] or p["trans_text"]
        sys_p, usr_p = build_polish_messages(
            book["genre_preset"], [{"id": para_id, "src": p["src_clean_text"], "en": cur_en}]
        )
        data, _ = await llm.chat_json(sys_p, usr_p, TRANSLATION_JSON_SCHEMA, schema_name="polish_one", temperature=0.25)
        en_out = str((data.get("translations") or [{}])[0].get("en", cur_en)).strip()
        with app_state.db.write_conn() as conn:
            conn.execute(
                "UPDATE paragraphs SET polish_text = ?, manual_override = NULL, status = 'done', qa_flags_json = '[]' WHERE id = ?",
                (en_out, para_id),
            )
    else:
        matched = [dict(g) for g in glossary if g["src_term"] in p["src_clean_text"]]
        prev_ctx = [{"en": r["en"]} for r in reversed(prev_rows)]
        sys_p, usr_p = build_translation_messages(
            genre_preset=book["genre_preset"],
            honorifics_mode=book["honorifics_mode"],
            batch_items=[{"id": para_id, "text": p["src_clean_text"]}],
            matched_glossary=matched,
            prev_context=prev_ctx,
            rolling_summary="",
        )
        data, _ = await llm.chat_json(sys_p, usr_p, TRANSLATION_JSON_SCHEMA, schema_name="retrans_one", temperature=0.2)
        en_out = str((data.get("translations") or [{}])[0].get("en", "")).strip()
        with app_state.db.write_conn() as conn:
            conn.execute(
                "UPDATE paragraphs SET trans_text = ?, manual_override = NULL, polish_text = NULL, status = 'done', qa_flags_json = '[]' WHERE id = ?",
                (en_out, para_id),
            )

    app_state.db.refresh_book_counts(p["book_id"])
    return {"id": para_id, "effective_en": en_out}
