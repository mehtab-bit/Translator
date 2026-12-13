from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.config import EXPORTS_DIR, UPLOADS_DIR
from app.deps import app_state
from app.epub.exporter import export_book_epub
from app.epub.parser import ingest_epub_to_db
from app.epub.snapshots import (
    SNAPSHOT_KINDS,
    SnapshotBlocked,
    SnapshotError,
    build_snapshot,
    chapter_readiness,
)
from app.model_profiles import ProfileError, get_profile
from app.priority import (
    PriorityError,
    cancel_priority_range,
    create_priority_range,
    list_priority_ranges,
)

router = APIRouter(prefix="/api/books", tags=["books"])


class BookPatchRequest(BaseModel):
    title_en: str | None = None
    author_en: str | None = None
    genre_preset: str | None = None
    honorifics_mode: str | None = None
    model_name: str | None = None
    profile: str | None = None
    polish_enabled: bool | None = None
    critic_enabled: bool | None = None
    consistency_enabled: bool | None = None
    max_batch_src_tokens: int | None = None
    max_batch_paras: int | None = None


class ExportRequest(BaseModel):
    mode: str = "preserve"  # 'preserve' or 'clean'
    include_untranslated: bool = True


class SnapshotRequest(BaseModel):
    kind: str = "early"  # 'early' or 'final'
    chapter_from: int
    chapter_to: int
    # Early snapshots block on failed paragraphs by default; this is the
    # explicit opt-in that ships a placeholder instead.
    allow_errors: bool = False


class PriorityRangeRequest(BaseModel):
    chapter_from: int
    chapter_to: int


@router.get("")
def list_books() -> list[dict[str, Any]]:
    with app_state.db.read_conn() as conn:
        rows = conn.execute(
            """
            SELECT b.*,
                (SELECT COUNT(*) FROM paragraphs p WHERE p.book_id = b.id AND p.status = 'qa_flagged') AS qa_flagged_count,
                (SELECT COUNT(*) FROM paragraphs p WHERE p.book_id = b.id AND p.status = 'error') AS error_count,
                (SELECT COUNT(*) FROM paragraphs p WHERE p.book_id = b.id AND p.stale = 1) AS stale_count,
                (SELECT COUNT(*) FROM glossary g WHERE g.book_id = b.id) AS glossary_count
            FROM books b
            ORDER BY b.updated_at DESC, b.id DESC
            """
        ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["settings"] = app_state.db.parse_json_field(d.pop("settings_json", "{}"), {})
        pct = round((d["done_paras"] / d["total_paras"]) * 100, 1) if d["total_paras"] > 0 else 0.0
        d["progress_pct"] = pct
        items.append(d)
    return items


@router.post("/upload")
async def upload_epub(
    file: UploadFile = File(...),
    genre_preset: str | None = Form(None),
    honorifics_mode: str = Form("keep"),
    source_lang: str | None = Form(None),
    filter_watermarks: bool = Form(True),
    seed_cultivation_glossary: bool = Form(True),
) -> dict[str, Any]:
    if not file.filename or not file.filename.lower().endswith(".epub"):
        raise HTTPException(status_code=400, detail="Only .epub files are supported")

    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = f"{uuid.uuid4().hex[:8]}_{Path(file.filename).name}"
    dest_path = UPLOADS_DIR / safe_name

    with open(dest_path, "wb") as fp:
        shutil.copyfileobj(file.file, fp)

    try:
        book_id = ingest_epub_to_db(
            db=app_state.db,
            epub_path=dest_path,
            genre_preset=genre_preset or None,
            honorifics_mode=honorifics_mode,
            lang_override=source_lang or None,
            filter_watermarks=filter_watermarks,
            seed_cultivation_glossary=seed_cultivation_glossary,
        )
    except Exception as exc:
        dest_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Failed to parse EPUB: {exc}") from exc

    return {"book_id": book_id}


@router.get("/{book_id}")
def get_book(book_id: int) -> dict[str, Any]:
    with app_state.db.read_conn() as conn:
        row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Book not found")
        d = dict(row)
        d["settings"] = app_state.db.parse_json_field(d.pop("settings_json", "{}"), {})
        return d


@router.patch("/{book_id}")
def update_book(book_id: int, body: BookPatchRequest) -> dict[str, Any]:
    with app_state.db.write_conn() as conn:
        row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Book not found")
        settings = app_state.db.parse_json_field(row["settings_json"], {})
        if body.model_name is not None:
            settings["model_name"] = body.model_name
        if body.profile is not None:
            if body.profile == "":
                settings.pop("profile", None)
            else:
                try:
                    profile = get_profile(body.profile)
                except ProfileError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                if "translate" not in profile.roles:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Profile {profile.name!r} cannot be used for translation",
                    )
                settings["profile"] = body.profile
        if body.polish_enabled is not None:
            settings["polish_enabled"] = body.polish_enabled
        if body.critic_enabled is not None:
            settings["critic_enabled"] = body.critic_enabled
        if body.consistency_enabled is not None:
            settings["consistency_enabled"] = body.consistency_enabled
        if body.max_batch_src_tokens is not None:
            settings["max_batch_src_tokens"] = max(200, min(1200, body.max_batch_src_tokens))
        if body.max_batch_paras is not None:
            settings["max_batch_paras"] = max(1, min(16, body.max_batch_paras))

        conn.execute(
            """
            UPDATE books
            SET title_en = COALESCE(?, title_en),
                author_en = COALESCE(?, author_en),
                genre_preset = COALESCE(?, genre_preset),
                honorifics_mode = COALESCE(?, honorifics_mode),
                settings_json = ?,
                updated_at = datetime('now')
            WHERE id = ?
            """,
            (
                body.title_en,
                body.author_en,
                body.genre_preset,
                body.honorifics_mode,
                json.dumps(settings),
                book_id,
            ),
        )
    return get_book(book_id)


@router.delete("/{book_id}")
def delete_book(book_id: int) -> dict[str, Any]:
    if app_state.worker and app_state.worker.is_busy() and app_state.worker.active_book_id == book_id:
        raise HTTPException(status_code=409, detail="Pause translation before deleting this book")
    with app_state.db.write_conn() as conn:
        row = conn.execute("SELECT epub_path FROM books WHERE id = ?", (book_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Book not found")
        epub_path = Path(row["epub_path"])
        conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
    epub_path.unlink(missing_ok=True)
    return {"deleted": book_id}


@router.get("/{book_id}/priority-ranges")
def get_priority_ranges(book_id: int) -> list[dict[str, Any]]:
    return list_priority_ranges(app_state.db, book_id)


@router.post("/{book_id}/priority-ranges")
def create_priority(book_id: int, body: PriorityRangeRequest) -> dict[str, Any]:
    try:
        return create_priority_range(app_state.db, book_id, body.chapter_from, body.chapter_to)
    except PriorityError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{book_id}/priority-ranges/{range_id}")
def delete_priority(book_id: int, range_id: int) -> dict[str, Any]:
    try:
        return cancel_priority_range(app_state.db, book_id, range_id)
    except PriorityError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/{book_id}/readiness")
def export_readiness(
    book_id: int, chapter_from: int, chapter_to: int
) -> dict[str, Any]:
    """Per-chapter export readiness for a range (drives the export preview)."""
    try:
        return chapter_readiness(app_state.db, book_id, chapter_from, chapter_to)
    except SnapshotError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{book_id}/snapshots")
def create_snapshot(book_id: int, body: SnapshotRequest) -> dict[str, Any]:
    if body.kind not in SNAPSHOT_KINDS:
        raise HTTPException(status_code=400, detail=f"kind must be one of {SNAPSHOT_KINDS}")
    try:
        return build_snapshot(
            app_state.db,
            book_id,
            body.kind,
            body.chapter_from,
            body.chapter_to,
            mode="clean",
            allow_errors=body.allow_errors,
            output_dir=EXPORTS_DIR,
        )
    except SnapshotBlocked as exc:
        raise HTTPException(
            status_code=409, detail={"message": str(exc), **exc.readiness}
        ) from exc
    except SnapshotError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{book_id}/snapshots")
def list_snapshots(book_id: int) -> list[dict[str, Any]]:
    with app_state.db.read_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, book_id, snapshot_id, kind, chapter_from, chapter_to, mode,
                   file_sha256, file_size, pipeline_rev, glossary_rev, model_profile,
                   created_at,
                   CASE WHEN file_path IS NULL THEN 0 ELSE 1 END AS has_file
            FROM export_snapshots
            WHERE book_id = ?
            ORDER BY id DESC
            """,
            (book_id,),
        ).fetchall()
    return [dict(r) for r in rows]


@router.get("/{book_id}/snapshots/{snapshot_id}/download")
def download_snapshot(book_id: int, snapshot_id: str) -> FileResponse:
    with app_state.db.read_conn() as conn:
        row = conn.execute(
            "SELECT * FROM export_snapshots WHERE book_id = ? AND snapshot_id = ?",
            (book_id, snapshot_id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Snapshot not found")

    path = Path(row["file_path"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="Snapshot file is missing")
    if path.resolve().parent != EXPORTS_DIR.resolve():
        raise HTTPException(status_code=410, detail="Snapshot file moved outside exports/")

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != row["file_sha256"]:
        raise HTTPException(
            status_code=409,
            detail="Snapshot file no longer matches its recorded checksum",
        )

    return FileResponse(
        path=path,
        media_type="application/epub+zip",
        filename=path.name,
    )


@router.post("/{book_id}/export")
def export_book(book_id: int, body: ExportRequest) -> dict[str, str]:
    if body.mode not in ("preserve", "clean"):
        raise HTTPException(status_code=400, detail="mode must be 'preserve' or 'clean'")
    try:
        out_path = export_book_epub(
            db=app_state.db,
            book_id=book_id,
            mode=body.mode,
            include_untranslated=body.include_untranslated,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "filename": out_path.name,
        "path": str(out_path),
        "download_url": f"/api/books/exports/{out_path.name}",
    }


@router.get("/exports/{filename}")
def download_export(filename: str) -> FileResponse:
    safe_path = (EXPORTS_DIR / Path(filename).name).resolve()
    if safe_path.parent != EXPORTS_DIR.resolve() or not safe_path.exists():
        raise HTTPException(status_code=404, detail="Export file not found")
    return FileResponse(
        path=safe_path,
        media_type="application/epub+zip",
        filename=safe_path.name,
    )
