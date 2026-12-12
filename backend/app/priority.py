"""Priority ranges: ask the worker to translate a later chapter range next.

Normal translation walks chapters in order. A priority range raises the
``paragraphs.priority_rank`` of its still-pending rows, and the worker picks the
highest rank first::

    ORDER BY priority_rank DESC, chapter_id ASC, para_index ASC

Ranks increase monotonically per book, so the most recently requested range
wins. Progress is still tracked purely by paragraph status, so pausing or
killing the process mid-range resumes exactly where it stopped.
"""

from __future__ import annotations

from typing import Any

from app.db import Database


class PriorityError(ValueError):
    """The requested range is invalid."""


def _chapter_ids(db: Database, book_id: int, chapter_from: int, chapter_to: int) -> list[int]:
    with db.read_conn() as conn:
        rows = conn.execute(
            """
            SELECT id FROM chapters
            WHERE book_id = ? AND chapter_index BETWEEN ? AND ?
            ORDER BY chapter_index ASC
            """,
            (book_id, chapter_from, chapter_to),
        ).fetchall()
    return [int(r["id"]) for r in rows]


def create_priority_range(
    db: Database, book_id: int, chapter_from: int, chapter_to: int
) -> dict[str, Any]:
    if chapter_from < 1 or chapter_to < chapter_from:
        raise PriorityError("chapter_from must be >= 1 and <= chapter_to")

    chapter_ids = _chapter_ids(db, book_id, chapter_from, chapter_to)
    if not chapter_ids:
        raise PriorityError("No chapters in the requested range")

    placeholders = ",".join("?" for _ in chapter_ids)
    with db.write_conn() as conn:
        book = conn.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone()
        if book is None:
            raise PriorityError(f"Book {book_id} not found")

        next_rank = (
            conn.execute(
                "SELECT COALESCE(MAX(rank), 0) + 1 FROM priority_ranges WHERE book_id = ?",
                (book_id,),
            ).fetchone()[0]
        )
        total = conn.execute(
            f"""
            SELECT COUNT(*) FROM paragraphs
            WHERE chapter_id IN ({placeholders}) AND status NOT IN ('skipped', 'done', 'qa_flagged')
            """,
            chapter_ids,
        ).fetchone()[0]

        cursor = conn.execute(
            """
            INSERT INTO priority_ranges
                (book_id, chapter_from, chapter_to, rank, status, total_paras)
            VALUES (?, ?, ?, ?, 'active', ?)
            """,
            (book_id, chapter_from, chapter_to, next_rank, total),
        )
        range_id = cursor.lastrowid

        # Only pending work is re-ranked: done rows keep their history, and
        # skipped rows are never translated at all.
        conn.execute(
            f"""
            UPDATE paragraphs
            SET priority_rank = ?
            WHERE chapter_id IN ({placeholders}) AND status = 'pending'
            """,
            (next_rank, *chapter_ids),
        )

    db.log_job(
        book_id,
        "info",
        f"Priority range chapters {chapter_from}-{chapter_to} (rank {next_rank}, "
        f"{total} paragraph(s) to translate).",
    )
    return get_priority_range(db, book_id, int(range_id))  # type: ignore[arg-type]


def _progress(db: Database, row: Any) -> dict[str, int]:
    with db.read_conn() as conn:
        counts = conn.execute(
            """
            SELECT
                SUM(CASE WHEN p.status IN ('done', 'qa_flagged', 'suppressed') THEN 1 ELSE 0 END),
                SUM(CASE WHEN p.status = 'pending' THEN 1 ELSE 0 END),
                SUM(CASE WHEN p.status = 'error' THEN 1 ELSE 0 END),
                COUNT(*)
            FROM paragraphs p
            JOIN chapters c ON c.id = p.chapter_id
            WHERE c.book_id = ? AND c.chapter_index BETWEEN ? AND ?
              AND p.status != 'skipped'
            """,
            (row["book_id"], row["chapter_from"], row["chapter_to"]),
        ).fetchone()
    done = int(counts[0] or 0)
    pending = int(counts[1] or 0)
    error = int(counts[2] or 0)
    total = int(counts[3] or 0)
    return {"done": done, "pending": pending, "error": error, "total": total}


def get_priority_range(db: Database, book_id: int, range_id: int) -> dict[str, Any]:
    with db.read_conn() as conn:
        row = conn.execute(
            "SELECT * FROM priority_ranges WHERE book_id = ? AND id = ?",
            (book_id, range_id),
        ).fetchone()
    if row is None:
        raise PriorityError(f"Priority range {range_id} not found")
    item = dict(row)
    item.update(_progress(db, row))
    return item


def list_priority_ranges(db: Database, book_id: int) -> list[dict[str, Any]]:
    refresh_priority_ranges(db, book_id)
    with db.read_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM priority_ranges
            WHERE book_id = ?
            ORDER BY rank DESC, id DESC
            """,
            (book_id,),
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item.update(_progress(db, row))
        items.append(item)
    return items


def cancel_priority_range(db: Database, book_id: int, range_id: int) -> dict[str, Any]:
    with db.write_conn() as conn:
        row = conn.execute(
            "SELECT * FROM priority_ranges WHERE book_id = ? AND id = ?",
            (book_id, range_id),
        ).fetchone()
        if row is None:
            raise PriorityError(f"Priority range {range_id} not found")
        chapter_ids = [
            int(r["id"])
            for r in conn.execute(
                """
                SELECT id FROM chapters
                WHERE book_id = ? AND chapter_index BETWEEN ? AND ?
                """,
                (book_id, row["chapter_from"], row["chapter_to"]),
            ).fetchall()
        ]
        conn.execute(
            "UPDATE priority_ranges SET status = 'cancelled', updated_at = datetime('now') WHERE id = ?",
            (range_id,),
        )
        if chapter_ids:
            placeholders = ",".join("?" for _ in chapter_ids)
            # Rows already translated remain translated; only re-rank pending work.
            conn.execute(
                f"""
                UPDATE paragraphs
                SET priority_rank = 0
                WHERE chapter_id IN ({placeholders}) AND status = 'pending'
                  AND priority_rank = ?
                """,
                (*chapter_ids, row["rank"]),
            )

    db.log_job(
        book_id,
        "info",
        f"Priority range chapters {row['chapter_from']}-{row['chapter_to']} cancelled.",
    )
    return get_priority_range(db, book_id, range_id)


def refresh_priority_ranges(db: Database, book_id: int) -> None:
    """Mark active ranges whose paragraphs all have a final status as completed."""
    with db.write_conn() as conn:
        active = conn.execute(
            "SELECT * FROM priority_ranges WHERE book_id = ? AND status = 'active'",
            (book_id,),
        ).fetchall()
        for row in active:
            pending = conn.execute(
                """
                SELECT COUNT(*) FROM paragraphs p
                JOIN chapters c ON c.id = p.chapter_id
                WHERE c.book_id = ? AND c.chapter_index BETWEEN ? AND ?
                  AND p.status = 'pending'
                """,
                (book_id, row["chapter_from"], row["chapter_to"]),
            ).fetchone()[0]
            if not pending:
                conn.execute(
                    """
                    UPDATE priority_ranges
                    SET status = 'completed', updated_at = datetime('now')
                    WHERE id = ?
                    """,
                    (row["id"],),
                )
