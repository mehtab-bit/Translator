"""Immutable export snapshots.

An early snapshot freezes a chapter range while the rest of the book keeps
translating. The file and its row are never modified afterwards; building the
same range again creates a new snapshot with a new ID.

Ordering guarantees:
- The EPUB is written to a temporary file in the destination directory and
  renamed with ``os.replace`` only after it is complete.
- The database row is inserted after the rename, so a crash can leave an
  orphan file but never a row pointing at a missing/half-written file.
- ``file_sha256`` is verified on download.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from app.config import EXPORTS_DIR, PIPELINE_REV
from app.db import Database
from app.epub.exporter import export_book_epub

ERROR_PLACEHOLDER = "[Translation unavailable]"
SNAPSHOT_KINDS = ("early", "final")


class SnapshotError(ValueError):
    """The requested snapshot cannot be built."""


class SnapshotBlocked(SnapshotError):
    """The range is not ready (pending or failed paragraphs)."""

    def __init__(self, message: str, readiness: dict[str, Any]) -> None:
        super().__init__(message)
        self.readiness = readiness


def _safe_stem(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("._")
    return (stem or "book")[:80]


def _chapter_range(db: Database, book_id: int, first: int, last: int) -> list[Any]:
    with db.read_conn() as conn:
        return conn.execute(
            """
            SELECT * FROM chapters
            WHERE book_id = ? AND chapter_index BETWEEN ? AND ?
            ORDER BY chapter_index ASC
            """,
            (book_id, first, last),
        ).fetchall()


def chapter_readiness(
    db: Database, book_id: int, chapter_from: int, chapter_to: int
) -> dict[str, Any]:
    """Per-chapter status counts for an export range."""
    if chapter_from > chapter_to:
        raise SnapshotError("chapter_from must be <= chapter_to")
    chapters = _chapter_range(db, book_id, chapter_from, chapter_to)
    if not chapters:
        raise SnapshotError("No chapters in the requested range")

    with db.read_conn() as conn:
        chapter_ids = [ch["id"] for ch in chapters]
        placeholders = ",".join("?" for _ in chapter_ids)
        rows = conn.execute(
            f"""
            SELECT chapter_id, status, COUNT(*) AS n, SUM(stale) AS stale_n
            FROM paragraphs
            WHERE chapter_id IN ({placeholders})
            GROUP BY chapter_id, status
            """,
            chapter_ids,
        ).fetchall()

    counts: dict[int, dict[str, int]] = {}
    stale_counts: dict[int, int] = {}
    for row in rows:
        counts.setdefault(row["chapter_id"], {})[row["status"]] = int(row["n"])
        stale_counts[row["chapter_id"]] = stale_counts.get(row["chapter_id"], 0) + int(
            row["stale_n"] or 0
        )

    items: list[dict[str, Any]] = []
    totals = {
        "total": 0,
        "done": 0,
        "flagged": 0,
        "error": 0,
        "pending": 0,
        "skipped": 0,
        "suppressed": 0,
        "stale": 0,
    }
    for ch in chapters:
        c = counts.get(ch["id"], {})
        total = sum(c.values())
        done = c.get("done", 0)
        flagged = c.get("qa_flagged", 0)
        error = c.get("error", 0)
        pending = c.get("pending", 0)
        skipped = c.get("skipped", 0)
        suppressed = c.get("suppressed", 0)
        stale = stale_counts.get(ch["id"], 0)
        # Suppressed blocks never block an export, and a chapter made only of
        # suppressed/skipped rows never needs the per-chapter stages to run.
        processed = done + flagged + skipped + suppressed
        eligible = pending == 0 and error == 0 and (
            ch["status"] == "done" or processed == total
        )
        items.append(
            {
                "chapter_id": ch["id"],
                "chapter_index": ch["chapter_index"],
                "title": ch["title_en"] or ch["title_src"] or f"Chapter {ch['chapter_index']}",
                "total": total,
                "done": done,
                "flagged": flagged,
                "error": error,
                "pending": pending,
                "skipped": skipped,
                "suppressed": suppressed,
                "stale": stale,
                "eligible": eligible,
            }
        )
        totals["total"] += total
        totals["done"] += done
        totals["flagged"] += flagged
        totals["error"] += error
        totals["pending"] += pending
        totals["skipped"] += skipped
        totals["suppressed"] += suppressed
        totals["stale"] += stale

    return {
        "book_id": book_id,
        "chapter_from": chapter_from,
        "chapter_to": chapter_to,
        "chapters": items,
        "totals": totals,
        "eligible": all(item["eligible"] for item in items),
    }


def _manifest(
    db: Database,
    book_id: int,
    readiness: dict[str, Any],
    *,
    include_placeholder: bool,
) -> dict[str, Any]:
    """Hash exactly the text the exporter will emit, per chapter."""
    chapters: list[dict[str, Any]] = []
    with db.read_conn() as conn:
        for item in readiness["chapters"]:
            rows = conn.execute(
                """
                SELECT status, trans_text, polish_text, manual_override
                FROM paragraphs
                WHERE chapter_id = ?
                ORDER BY para_index ASC
                """,
                (item["chapter_id"],),
            ).fetchall()
            pieces: list[str] = []
            for row in rows:
                text = Database.effective_translation(row)
                if text is None:
                    text = ERROR_PLACEHOLDER if include_placeholder else ""
                if row["status"] == "skipped" and not text:
                    continue
                if row["status"] == "suppressed":
                    continue
                pieces.append(text)
            digest = hashlib.sha256("\n".join(pieces).encode("utf-8")).hexdigest()
            chapters.append(
                {
                    "chapter_index": item["chapter_index"],
                    "chapter_id": item["chapter_id"],
                    "title": item["title"],
                    "sha256": digest,
                    "paragraphs": item["total"],
                    "qa_flagged": item["flagged"],
                    "failed": item["error"],
                }
            )
    return {
        "book_id": book_id,
        "pipeline_rev": PIPELINE_REV,
        "chapters": chapters,
        "totals": readiness["totals"],
    }


def build_snapshot(
    db: Database,
    book_id: int,
    kind: str,
    chapter_from: int,
    chapter_to: int,
    *,
    mode: str = "clean",
    allow_errors: bool = False,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    if kind not in SNAPSHOT_KINDS:
        raise SnapshotError(f"kind must be one of {SNAPSHOT_KINDS}")
    if mode != "clean":
        raise SnapshotError("Snapshot exports support mode='clean' only")

    readiness = chapter_readiness(db, book_id, chapter_from, chapter_to)
    if readiness["totals"]["pending"]:
        raise SnapshotBlocked(
            f"{readiness['totals']['pending']} paragraph(s) in this range are still pending",
            readiness,
        )
    if readiness["totals"]["error"] and not allow_errors:
        raise SnapshotBlocked(
            f"{readiness['totals']['error']} paragraph(s) in this range have no translation",
            readiness,
        )
    if kind == "final" and readiness["totals"].get("stale"):
        raise SnapshotBlocked(
            f"{readiness['totals']['stale']} paragraph(s) in this range are stale after a "
            "glossary change; let the revision pass finish before the final export",
            readiness,
        )

    with db.read_conn() as conn:
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    if book is None:
        raise SnapshotError(f"Book {book_id} not found")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    snapshot_id = f"{stamp}-{uuid.uuid4().hex[:6]}"
    stem = _safe_stem(book["title_en"] or book["title_src"] or f"book_{book_id}")
    if kind == "early":
        filename = f"{stem}_{book_id}_early_ch{chapter_from}-{chapter_to}_{snapshot_id}.epub"
    else:
        filename = f"{stem}_{book_id}_final_{snapshot_id}.epub"

    out_dir = output_dir or EXPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = out_dir / filename
    tmp_path = out_dir / f".{filename}.tmp"
    if final_path.exists():
        raise SnapshotError(f"Snapshot file already exists: {final_path.name}")

    settings = db.parse_json_field(book["settings_json"], {})
    manifest: dict[str, Any] | None = None
    try:
        export_book_epub(
            db,
            book_id,
            mode="clean",
            include_untranslated=allow_errors,
            chapter_from=chapter_from,
            chapter_to=chapter_to,
            error_placeholder=ERROR_PLACEHOLDER if allow_errors else None,
            out_path=tmp_path,
        )
        manifest = _manifest(
            db,
            book_id,
            readiness,
            include_placeholder=allow_errors,
        )
        manifest["snapshot_id"] = snapshot_id
        manifest["kind"] = kind
        manifest["chapter_from"] = chapter_from
        manifest["chapter_to"] = chapter_to
        manifest["mode"] = mode
        os.replace(tmp_path, final_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    digest = hashlib.sha256()
    with final_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    file_sha = digest.hexdigest()
    file_size = final_path.stat().st_size

    manifest_path = final_path.with_name(final_path.stem + ".manifest.json")
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    with db.write_conn() as conn:
        cursor = conn.execute(
            """
            INSERT INTO export_snapshots
                (book_id, snapshot_id, kind, chapter_from, chapter_to, mode,
                 file_path, file_sha256, file_size, pipeline_rev, glossary_rev,
                 model_profile, manifest_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                book_id,
                snapshot_id,
                kind,
                chapter_from,
                chapter_to,
                mode,
                str(final_path),
                file_sha,
                file_size,
                PIPELINE_REV,
                int(book["glossary_rev"] or 0),
                settings.get("profile") or settings.get("model_name"),
                json.dumps(manifest, ensure_ascii=False),
            ),
        )
        row = conn.execute(
            "SELECT * FROM export_snapshots WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
    return dict(row)
