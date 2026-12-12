from __future__ import annotations

from typing import Any

from app.db import Database
from app.llm.client import LocalLLMClient, SCOUT_JSON_SCHEMA
from app.translator.prompts import build_scout_messages


async def run_entity_scout(
    db: Database,
    llm: LocalLLMClient,
    book_id: int,
    chapter_start: int = 1,
    chapter_end: int = 3,
) -> list[dict[str, Any]]:
    """Extract proper nouns and domain terms across selected chapters and store unlocked glossary entries."""
    # Wide ranges (e.g. a whole book) are sampled evenly instead of only reading
    # the opening chapters, so major late-book characters are discovered too.
    span = max(1, chapter_end - chapter_start + 1)
    step = max(1, span // 12)

    with db.read_conn() as conn:
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book:
            raise ValueError(f"Book {book_id} not found")

        paras = conn.execute(
            """
            SELECT p.src_clean_text
            FROM paragraphs p
            JOIN chapters c ON c.id = p.chapter_id
            WHERE p.book_id = ?
              AND c.chapter_index BETWEEN ? AND ?
              AND ((c.chapter_index - ?) % ?) = 0
              AND p.status != 'skipped'
            ORDER BY c.chapter_index ASC, p.para_index ASC
            LIMIT 100
            """,
            (book_id, chapter_start, chapter_end, chapter_start, step),
        ).fetchall()

        ruby_rows = conn.execute(
            "SELECT surface, reading, occurrences FROM ruby_hints WHERE book_id = ? ORDER BY occurrences DESC LIMIT 50",
            (book_id,),
        ).fetchall()

    if not paras:
        return []

    sample_text = "\n".join(r["src_clean_text"] for r in paras)
    ruby_hints = [dict(r) for r in ruby_rows]
    sys_prompt, user_prompt = build_scout_messages(
        source_lang=book["source_lang"],
        genre_preset=book["genre_preset"],
        sample_text=sample_text,
        ruby_hints=ruby_hints,
    )

    data, _ = await llm.chat_json(
        system_prompt=sys_prompt,
        user_prompt=user_prompt,
        schema=SCOUT_JSON_SCHEMA,
        schema_name="entity_scout",
        temperature=0.15,
        max_tokens=1500,
    )
    terms = data.get("terms") or []
    added: list[dict[str, Any]] = []

    with db.write_conn() as conn:
        for t in terms:
            src_term = str(t.get("src_term", "")).strip()
            en_term = str(t.get("en_term", "")).strip()
            category = str(t.get("category", "term")).strip()
            gender = t.get("gender_pronoun")
            notes = str(t.get("notes", "")).strip()
            if not src_term or not en_term:
                continue

            existing = conn.execute(
                "SELECT id, locked, source FROM glossary WHERE book_id = ? AND src_term = ?",
                (book_id, src_term),
            ).fetchone()

            if existing:
                conn.execute(
                    "UPDATE glossary SET occurrences = occurrences + 1 WHERE id = ?",
                    (existing["id"],),
                )
                # User edits (and pre-migration rows, which are treated as
                # user-owned) are authoritative: never rewrite them.
                if existing["locked"] or existing["source"] != "scout":
                    continue
                conn.execute(
                    """
                    UPDATE glossary
                    SET en_term = ?, category = ?, gender_pronoun = COALESCE(?, gender_pronoun), notes = ?
                    WHERE id = ?
                    """,
                    (en_term, category, gender, notes, existing["id"]),
                )
            else:
                reading = next((r["reading"] for r in ruby_hints if r["surface"] == src_term), None)
                conn.execute(
                    """
                    INSERT INTO glossary (book_id, src_term, reading, en_term, category, gender_pronoun, notes, locked, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'scout')
                    """,
                    (book_id, src_term, reading, en_term, category, gender, notes),
                )
            added.append(
                {
                    "src_term": src_term,
                    "en_term": en_term,
                    "category": category,
                    "gender_pronoun": gender,
                }
            )

    db.log_job(book_id, "info", f"Entity scout discovered/updated {len(added)} glossary terms (ch {chapter_start}-{chapter_end}).")
    return added
