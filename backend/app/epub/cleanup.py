"""Review queue and user decisions for Phase A cleanup.

A suppression is never final: every suppressed block stays in the database with
its class, confidence, and the rule that fired. The review endpoints let the
user restore a block (it goes back to ``pending`` and gets translated) or
confirm it, and decisions are keyed by normalized text so one confirmation
applies to every occurrence in the book and survives re-runs.
"""

from __future__ import annotations

from typing import Any

from app.db import Database
from app.epub.classify import (
    BLOCK_CLASSES,
    classify_block,
    detect_repetition,
    needs_review,
    normalize_source,
    position_bucket,
    text_hash,
)
from app.epub.normalizer import (
    is_mostly_watermark,
    is_ornamental_divider,
    is_watermark_line,
)

JUNK_CLASSES = ("promo", "watermark", "navigation", "author_note")
# 5.7: an unusually high suppression rate should stop and ask for review.
REVIEW_RATIO_WARN = 0.03


def _stays_skipped(text: str) -> bool:
    """Whether a legacy ``skipped`` row is still junk under today's rules.

    Older builds dropped any block that *matched* an ad pattern, including
    narrative paragraphs that only contained an inline site URL. Reclassify
    gives such blocks back instead of leaving the text missing from the book.
    """
    stripped = (text or "").strip()
    if not stripped:
        return True
    if is_ornamental_divider(stripped):
        return True
    return is_watermark_line(stripped) and is_mostly_watermark(stripped)


class CleanupError(ValueError):
    """The requested cleanup action is invalid."""


def summary(db: Database, book_id: int) -> dict[str, Any]:
    with db.read_conn() as conn:
        classes = {
            row["block_class"]: int(row["n"])
            for row in conn.execute(
                """
                SELECT block_class, COUNT(*) AS n
                FROM paragraphs WHERE book_id = ? GROUP BY block_class
                """,
                (book_id,),
            ).fetchall()
        }
        states = {
            (row["suppress_state"] or "none"): int(row["n"])
            for row in conn.execute(
                """
                SELECT suppress_state, COUNT(*) AS n
                FROM paragraphs WHERE book_id = ? AND status = 'suppressed'
                GROUP BY suppress_state
                """,
                (book_id,),
            ).fetchall()
        }
        totals = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN status = 'suppressed' THEN 1 ELSE 0 END) AS suppressed,
                   SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skipped
            FROM paragraphs WHERE book_id = ?
            """,
            (book_id,),
        ).fetchone()
        pending_review = conn.execute(
            """
            SELECT COUNT(*) FROM paragraphs
            WHERE book_id = ?
              AND (status = 'suppressed'
                   OR (status = 'pending' AND block_class IN ('promo', 'watermark', 'navigation', 'author_note')
                       AND suppress_confidence IN ('high', 'medium')))
            """,
            (book_id,),
        ).fetchone()[0]

    total = int(totals["total"] or 0)
    suppressed = int(totals["suppressed"] or 0)
    ratio = suppressed / total if total else 0.0
    for name in BLOCK_CLASSES:
        classes.setdefault(name, 0)
    return {
        "book_id": book_id,
        "total_paras": total,
        "classes": classes,
        "suppressed": suppressed,
        "skipped": int(totals["skipped"] or 0),
        "suppress_ratio": round(ratio, 4),
        "review_count": int(pending_review),
        "needs_attention": bool(total and ratio > REVIEW_RATIO_WARN),
    }


def _context(db: Database, chapter_id: int, para_index: int, span: int = 2) -> dict[str, Any]:
    with db.read_conn() as conn:
        rows = conn.execute(
            """
            SELECT para_index, src_text FROM paragraphs
            WHERE chapter_id = ? AND para_index BETWEEN ? AND ?
            ORDER BY para_index ASC
            """,
            (chapter_id, para_index - span, para_index + span),
        ).fetchall()
    return {
        "before": [r["src_text"] for r in rows if r["para_index"] < para_index],
        "after": [r["src_text"] for r in rows if r["para_index"] > para_index],
    }


def review_items(db: Database, book_id: int, limit: int = 200) -> list[dict[str, Any]]:
    """Suppressed and uncertain blocks, grouped by repeated text."""
    with db.read_conn() as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.chapter_id, p.para_index, p.src_text, p.src_clean_text,
                   p.status, p.block_class, p.suppress_state, p.suppress_confidence,
                   p.suppress_reason, p.suppress_rule, p.source_hash,
                   c.chapter_index, c.title_en, c.title_src
            FROM paragraphs p
            JOIN chapters c ON c.id = p.chapter_id
            WHERE p.book_id = ?
              AND (p.status = 'suppressed'
                   OR (p.status = 'pending'
                       AND p.block_class IN ('promo', 'watermark', 'navigation', 'author_note')
                       AND p.suppress_confidence IN ('high', 'medium')))
            ORDER BY p.status DESC, p.block_class, p.chapter_id, p.para_index
            LIMIT ?
            """,
            (book_id, limit * 6),
        ).fetchall()

    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = row["source_hash"] or text_hash(row["src_clean_text"])
        if key not in grouped:
            grouped[key] = {
                "text_hash": key,
                "text": row["src_text"],
                "block_class": row["block_class"],
                "confidence": row["suppress_confidence"],
                "state": row["suppress_state"],
                "reason": row["suppress_reason"],
                "rule": row["suppress_rule"],
                "status": row["status"],
                "occurrences": [],
            }
        if len(grouped[key]["occurrences"]) < 20:
            grouped[key]["occurrences"].append(
                {
                    "paragraph_id": row["id"],
                    "chapter_index": row["chapter_index"],
                    "chapter_title": row["title_en"] or row["title_src"],
                    "para_index": row["para_index"],
                }
            )
    items = sorted(
        grouped.values(),
        key=lambda item: (item["status"] != "suppressed", -len(item["occurrences"])),
    )[:limit]

    # Attach two context lines around the first occurrence of each item.
    for item in items:
        first = item["occurrences"][0]
        with db.read_conn() as conn:
            row = conn.execute(
                "SELECT chapter_id FROM paragraphs WHERE id = ?", (first["paragraph_id"],)
            ).fetchone()
        if row is not None:
            item["context"] = _context(db, row["chapter_id"], first["para_index"])
    return items


def decisions(db: Database, book_id: int) -> list[dict[str, Any]]:
    with db.read_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM cleanup_decisions WHERE book_id = ? ORDER BY id DESC",
            (book_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def _apply_decision(
    conn: Any, book_id: int, hash_value: str, decision: str
) -> int:
    if decision == "suppress":
        return conn.execute(
            """
            UPDATE paragraphs
            SET status = 'suppressed', suppress_state = 'user', trans_text = COALESCE(trans_text, ''),
                updated_at = datetime('now')
            WHERE book_id = ? AND COALESCE(source_hash, '') = ? AND status != 'skipped'
            """,
            (book_id, hash_value),
        ).rowcount
    # 'keep' restores translated/translated-in-progress rows and returns
    # suppressed ones to the pending queue.
    return conn.execute(
        """
        UPDATE paragraphs
        SET status = CASE status WHEN 'suppressed' THEN 'pending' ELSE status END,
            suppress_state = 'restored',
            updated_at = datetime('now')
        WHERE book_id = ? AND COALESCE(source_hash, '') = ?
          AND status NOT IN ('skipped')
        """,
        (book_id, hash_value),
    ).rowcount


def set_decision(
    db: Database,
    book_id: int,
    hash_value: str,
    decision: str,
    block_class: str = "unknown",
    sample_text: str = "",
) -> dict[str, Any]:
    if decision not in ("suppress", "keep"):
        raise CleanupError("decision must be 'suppress' or 'keep'")
    if not hash_value:
        raise CleanupError("text_hash is required")

    with db.write_conn() as conn:
        exists = conn.execute(
            "SELECT 1 FROM paragraphs WHERE book_id = ? AND COALESCE(source_hash, '') = ? LIMIT 1",
            (book_id, hash_value),
        ).fetchone()
        if exists is None:
            raise CleanupError("No paragraph in this book matches that text hash")
        conn.execute(
            """
            INSERT INTO cleanup_decisions (book_id, text_hash, block_class, decision, source, sample_text)
            VALUES (?, ?, ?, ?, 'user', ?)
            ON CONFLICT(book_id, text_hash) DO UPDATE SET
                decision = excluded.decision,
                block_class = excluded.block_class,
                source = 'user',
                sample_text = excluded.sample_text
            """,
            (book_id, hash_value, block_class, decision, sample_text[:500]),
        )
        affected = _apply_decision(conn, book_id, hash_value, decision)

    db.refresh_book_counts(book_id)
    db.log_job(
        book_id,
        "info",
        f"Cleanup decision '{decision}' applied to {affected} paragraph(s).",
    )
    return {"text_hash": hash_value, "decision": decision, "affected": affected}


def reclassify(db: Database, book_id: int) -> dict[str, Any]:
    """Re-run the deterministic classifier, honouring recorded user decisions.

    Used after rule changes and to attach classes to books ingested by older
    builds. Rows that already have a translation are never suppressed.
    """
    with db.read_conn() as conn:
        chapters = conn.execute(
            "SELECT id, chapter_index FROM chapters WHERE book_id = ? ORDER BY chapter_index",
            (book_id,),
        ).fetchall()
        chapter_blocks: list[tuple[int, list[Any]]] = []
        for chapter in chapters:
            rows = conn.execute(
                """
                SELECT id, para_index, src_text, src_clean_text, status
                FROM paragraphs WHERE chapter_id = ? ORDER BY para_index ASC
                """,
                (chapter["id"],),
            ).fetchall()
            chapter_blocks.append((int(chapter["id"]), list(rows)))
        user_decisions = {
            row["text_hash"]: row["decision"]
            for row in conn.execute(
                "SELECT text_hash, decision FROM cleanup_decisions WHERE book_id = ?",
                (book_id,),
            ).fetchall()
        }

    repetition_map = detect_repetition(
        [[row["src_clean_text"] for row in rows] for _, rows in chapter_blocks]
    )

    suppressed = restored = 0
    with db.write_conn() as conn:
        for _, rows in chapter_blocks:
            total = len(rows)
            for row in rows:
                text = row["src_clean_text"] or row["src_text"]
                from_skip = row["status"] == "skipped"
                keep_skipped = from_skip and _stays_skipped(text)
                base_status = "pending" if from_skip and not keep_skipped else (
                    "skipped" if keep_skipped else row["status"]
                )
                decision = classify_block(
                    text,
                    position=position_bucket(row["para_index"], total),
                    repetition=repetition_map.get(normalize_source(text)),
                )
                hash_value = text_hash(text)
                user_choice = user_decisions.get(hash_value)

                if user_choice == "suppress":
                    new_status = "suppressed"
                    state = "user"
                elif user_choice == "keep":
                    new_status = "pending" if base_status in ("suppressed", "skipped") else base_status
                    state = "restored"
                elif decision.suppressed and base_status == "pending":
                    new_status = "suppressed"
                    state = "auto"
                elif base_status == "suppressed":
                    # Rules no longer justify it: give it back to the queue.
                    new_status = "pending"
                    state = "restored"
                else:
                    new_status = base_status
                    state = None

                if new_status == "suppressed" and base_status != "suppressed":
                    suppressed += 1
                if new_status == "pending" and (base_status == "suppressed" or from_skip):
                    restored += 1
                conn.execute(
                    """
                    UPDATE paragraphs
                    SET block_class = ?, suppress_confidence = ?, suppress_state = ?,
                        suppress_reason = ?, suppress_rule = ?, source_hash = ?,
                        status = ?, updated_at = datetime('now')
                    WHERE id = ?
                    """,
                    (
                        decision.block_class,
                        decision.confidence,
                        state,
                        decision.reason,
                        decision.rule,
                        hash_value,
                        new_status,
                        row["id"],
                    ),
                )

    db.refresh_book_counts(book_id)
    db.log_job(
        book_id,
        "info",
        f"Reclassified book: {suppressed} newly suppressed, {restored} restored.",
    )
    return {"suppressed": suppressed, "restored": restored, "summary": summary(db, book_id)}


def log_summary(db: Database, book_id: int) -> dict[str, Any]:
    """Log the post-ingest Phase A summary (and warn when suppression looks high)."""
    stats = summary(db, book_id)
    classes = ", ".join(f"{k}={v}" for k, v in stats["classes"].items() if v)
    db.log_job(
        book_id,
        "info",
        f"Phase A cleanup: {stats['suppressed']} suppressed, {stats['skipped']} skipped, "
        f"{stats['review_count']} to review ({classes}).",
    )
    if stats["needs_attention"]:
        db.log_job(
            book_id,
            "error",
            f"Cleanup suppressed {stats['suppress_ratio']:.1%} of blocks, above the 3% safety "
            "threshold. Review the cleanup queue before translating.",
        )
    return stats


__all__ = [
    "CleanupError",
    "decisions",
    "log_summary",
    "needs_review",
    "reclassify",
    "review_items",
    "set_decision",
    "summary",
]
